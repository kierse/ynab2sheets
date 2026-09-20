from datetime import date

import pytest

from ynab2sheets.rename_receipts import (
    LedgerRow,
    create_rename_plans,
    make_receipt_stem,
    parse_drive_file_id,
)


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
    assert plans[0].proposed_stem == "2026-02-03 — Exterminator — 100.00 — Pest control"


def test_create_rename_plans_rejects_ambiguous_duplicate_link() -> None:
    rows = [
        LedgerRow(3, date(2026, 2, 3), "One", -50, "", "same"),
        LedgerRow(4, date(2026, 2, 4), "Two", -50, "", "same"),
    ]

    with pytest.raises(ValueError, match="incompatible"):
        create_rename_plans(rows)
