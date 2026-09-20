import argparse
from datetime import date

import pytest

from ynab2sheets.rename_receipts import (
    LedgerRow,
    add_arguments,
    create_rename_plans,
    make_receipt_stem,
    parse_drive_file_id,
)


def test_add_arguments_parses_all_options() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        [
            "--ledger",
            "ledger.xlsx",
            "--credentials",
            "client.json",
            "--token",
            "token.json",
            "--year",
            "2025",
            "--sheet",
            "Audit",
            "--apply",
        ]
    )

    assert args.ledger.name == "ledger.xlsx"
    assert args.credentials.name == "client.json"
    assert args.token.name == "token.json"
    assert args.year == 2025
    assert args.sheet == "Audit"
    assert args.apply is True


def test_add_arguments_defaults_apply_to_false() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        [
            "--ledger",
            "ledger.xlsx",
            "--credentials",
            "client.json",
            "--token",
            "token.json",
            "--year",
            "2026",
            "--sheet",
            "Ledger",
        ]
    )

    assert args.ledger.name == "ledger.xlsx"
    assert args.credentials.name == "client.json"
    assert args.token.name == "token.json"
    assert args.apply is False


@pytest.mark.parametrize(
    "missing_option",
    ["--ledger", "--credentials", "--token", "--year", "--sheet"],
)
def test_add_arguments_requires_every_required_option(missing_option: str) -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)
    options = {
        "--ledger": "ledger.xlsx",
        "--credentials": "client.json",
        "--token": "token.json",
        "--year": "2026",
        "--sheet": "Ledger",
    }
    arguments = [
        item
        for option, value in options.items()
        if option != missing_option
        for item in (option, value)
    ]

    with pytest.raises(SystemExit):
        parser.parse_args(arguments)


def test_parse_drive_file_id() -> None:
    assert (
        parse_drive_file_id("https://drive.google.com/file/d/abc_123-XYZ/view")
        == "abc_123-XYZ"
    )
    assert parse_drive_file_id("https://example.test/no-file") is None


def test_make_receipt_stem_cleans_filename_parts() -> None:
    assert (
        make_receipt_stem(date(2026, 1, 2), "A/B Co.", -12.5, "Filter: 20x20")
        == "2026-01-02 — A B Co — 12.50 — Filter 20x20"
    )


def test_create_rename_plans_sums_rows_with_same_receipt() -> None:
    rows = [
        LedgerRow(3, date(2026, 2, 3), "Exterminator", -50, "Pest control", "same"),
        LedgerRow(4, date(2026, 2, 3), "Exterminator", -50, "", "same"),
    ]

    plans = create_rename_plans(rows)

    assert len(plans) == 1
    assert plans[0].row_numbers == (3, 4)
    assert plans[0].proposed_stem == (
        "2026-02-03 — Exterminator — 100.00 — Pest control"
    )


def test_create_rename_plans_rejects_ambiguous_duplicate_link() -> None:
    rows = [
        LedgerRow(3, date(2026, 2, 3), "One", -50, "", "same"),
        LedgerRow(4, date(2026, 2, 4), "Two", -50, "", "same"),
    ]

    with pytest.raises(ValueError, match="incompatible"):
        create_rename_plans(rows)
