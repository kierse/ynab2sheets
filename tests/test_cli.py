from pathlib import Path

import pytest

from ynab2sheets.cli import build_parser, main


def test_rename_is_available_as_a_subcommand(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["rename", "--help"])

    assert exit_status.value.code == 0
    output = capsys.readouterr().out
    assert "usage: ynab2sheets rename" in output
    assert "Preview or rename receipt files linked" in output


def test_intake_is_available_as_a_subcommand(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["intake", "--help"])

    assert exit_status.value.code == 0
    output = capsys.readouterr().out
    assert "usage: ynab2sheets intake" in output
    assert "Interactively standardize receipt filenames" in output


def test_upload_is_available_as_a_subcommand(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["upload", "--help"])

    assert exit_status.value.code == 0
    output = capsys.readouterr().out
    assert "usage: ynab2sheets upload" in output
    assert "Interactively standardize local receipt filenames" in output


def test_verbose_is_available_at_the_top_level() -> None:
    args = build_parser().parse_args(["--verbose", "sync"])

    assert args.verbose is True


def test_config_path_is_available_at_the_top_level() -> None:
    args = build_parser().parse_args(
        [
            "--config",
            "/tmp/ynab2sheets.toml",
            "rename",
            "--year",
            "2026",
            "--sheet-name",
            "Accountant View",
        ]
    )

    assert args.config == Path("/tmp/ynab2sheets.toml")


def test_sync_is_available_as_a_subcommand(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["sync", "--help"])

    assert exit_status.value.code == 0
    output = capsys.readouterr().out
    assert "usage: ynab2sheets sync" in output
    assert "Read cleared rental transactions from YNAB" in output


def test_match_receipts_is_available_as_a_subcommand(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["match-receipts", "--help"])

    assert exit_status.value.code == 0
    output = capsys.readouterr().out
    assert "usage: ynab2sheets match-receipts" in output
    assert "never changes Google Drive or Google Sheets" in output


def test_payee_id_is_available_as_a_subcommand(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["payee-id", "--help"])

    assert exit_status.value.code == 0
    output = capsys.readouterr().out
    assert "usage: ynab2sheets payee-id" in output
    assert "print its stable payee ID" in output


def test_category_id_is_available_as_a_subcommand(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["category-id", "--help"])

    assert exit_status.value.code == 0
    output = capsys.readouterr().out
    assert "usage: ynab2sheets category-id" in output
    assert "print its stable category ID" in output


def test_set_payee_is_available_as_a_subcommand(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["set-payee", "--help"])

    assert exit_status.value.code == 0
    output = capsys.readouterr().out
    assert "usage: ynab2sheets set-payee" in output
    assert "Audit Source ID" in output
