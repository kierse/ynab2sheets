from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from ynab2sheets.config import AppConfig
from ynab2sheets.match_receipts import (
    AuditEntry,
    AuditTransaction,
    ReceiptFile,
    aggregate_audit_transactions,
    match_receipts,
    parse_receipt_files,
    read_audit_entries,
    run,
)
from ynab2sheets.sync import AUDIT_HEADERS


def test_aggregate_audit_transactions_combines_split_rows() -> None:
    entries = (
        _audit_entry("split-main", "split-parent", "2026-09-02", "Home Depot", -10),
        _audit_entry("split-unit-1", "split-parent", "2026-09-02", "Home Depot", -20),
        _audit_entry("income", "income", "2026-09-02", "Tenant", 1000),
    )

    transactions, invalid = aggregate_audit_transactions(entries, 2026)

    assert transactions == (
        AuditTransaction(
            "split-parent",
            date(2026, 9, 2),
            "Home Depot",
            "homedepot",
            Decimal(30),
        ),
    )
    assert invalid == ()


def test_parse_receipt_files_requires_date_payee_and_cost() -> None:
    receipts, invalid = parse_receipt_files(
        {
            "matchable": "2026-09-01 - HOME DEPOT - 30.00 - nails.pdf",
            "missing-cost": "2026-09-01 - Home Depot - nails.pdf",
        }
    )

    assert receipts == (
        ReceiptFile(
            "matchable",
            "2026-09-01 - HOME DEPOT - 30.00 - nails.pdf",
            date(2026, 9, 1),
            "HOME DEPOT",
            "homedepot",
            Decimal(30),
        ),
    )
    assert invalid == (
        "'2026-09-01 - Home Depot - nails.pdf': filename needs a date, payee, and cost to match",
    )


def test_match_receipts_matches_only_one_to_one_candidates() -> None:
    receipt = _receipt("receipt", "2026-09-01 - Home Depot - 30.00 - nails.pdf")
    transaction = _transaction("parent", "2026-09-02", "Home Depot", 30)

    report = match_receipts((receipt,), (transaction,), 3)

    assert len(report.matches) == 1
    assert report.matches[0].receipt == receipt
    assert report.matches[0].transaction == transaction
    assert report.matches[0].date_difference_days == 1
    assert report.ambiguous_receipts == ()
    assert report.unmatched_receipts == ()
    assert report.unmatched_transactions == ()


def test_match_receipts_reports_colliding_receipts_as_ambiguous() -> None:
    first_receipt = _receipt(
        "first", "2026-09-01 - Home Depot - 30.00 - first purchase.pdf"
    )
    second_receipt = _receipt(
        "second", "2026-09-01 - Home Depot - 30.00 - second purchase.pdf"
    )
    transaction = _transaction("parent", "2026-09-02", "Home Depot", 30)

    report = match_receipts((first_receipt, second_receipt), (transaction,), 3)

    assert report.matches == ()
    assert [item.receipt.file_id for item in report.ambiguous_receipts] == [
        "first",
        "second",
    ]
    assert all(
        item.transactions == (transaction,) for item in report.ambiguous_receipts
    )


def test_read_audit_entries_requires_the_current_audit_headers() -> None:
    service = _FakeSheetsService(
        [
            list(AUDIT_HEADERS),
            _audit_sheet_row("source", "parent", "2026-09-02", "Home Depot", -30),
        ]
    )

    entries = read_audit_entries(service, "spreadsheet-id", "Audit")

    assert entries == (
        _audit_entry("source", "parent", "2026-09-02", "Home Depot", -30),
    )
    assert service.get_request == {
        "spreadsheetId": "spreadsheet-id",
        "range": "'Audit'!A:S",
        "majorDimension": "ROWS",
        "valueRenderOption": "UNFORMATTED_VALUE",
    }


def test_run_reports_a_match_without_writing_to_google(tmp_path: Path) -> None:
    messages: list[str] = []
    audit_entries = (_audit_entry("source", "parent", "2026-09-02", "Home Depot", -30),)

    result = run(
        argparse.Namespace(year=2026, settings=_settings(tmp_path)),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        audit_reader=lambda _service, _spreadsheet, _sheet: audit_entries,
        drive_file_lister=lambda _service, _folder: {
            "receipt": "2026-09-01 - Home Depot - 30.00 - nails.pdf"
        },
    )

    assert result == 0
    assert messages[:2] == ["Receipt matching report for 2026:", "Matched: 1"]
    assert messages[-1] == (
        "MATCH: 2026-09-01 - Home Depot - 30.00 - nails.pdf -> parent "
        "($30.00, 1 day(s) apart)"
    )


def _audit_entry(
    source_id: str, parent_id: str, transaction_date: str, payee: str, amount: int
) -> AuditEntry:
    return AuditEntry(
        source_id,
        parent_id,
        date.fromisoformat(transaction_date),
        payee,
        Decimal(amount),
    )


def _receipt(file_id: str, filename: str) -> ReceiptFile:
    receipts, invalid = parse_receipt_files({file_id: filename})
    assert not invalid
    return receipts[0]


def _transaction(
    parent_id: str, transaction_date: str, payee: str, amount: int
) -> AuditTransaction:
    return AuditTransaction(
        parent_id,
        date.fromisoformat(transaction_date),
        payee,
        "".join(character for character in payee.casefold() if character.isalnum()),
        Decimal(amount),
    )


def _audit_sheet_row(
    source_id: str, parent_id: str, transaction_date: str, payee: str, amount: int
) -> list[str]:
    values = [""] * len(AUDIT_HEADERS)
    values[0] = source_id
    values[1] = parent_id
    values[2] = transaction_date
    values[4] = payee
    values[10] = str(amount)
    return values


def _settings(tmp_path: Path) -> AppConfig:
    return AppConfig(
        credentials_path=tmp_path / "client.json",
        token_path=tmp_path / "google-token.json",
        spreadsheet_id="spreadsheet-id",
        ledger_sheet="Ledger",
        intake_folder_id="intake-folder-id",
        receipt_folder_ids={"2026": "receipts-folder-id"},
        ynab_access_token_path=tmp_path / "ynab-token.txt",
        ynab_budget_id="budget-id",
        ynab_category_group_prefix="🏠 10 Irene > ",
        ynab_ignore_flag="red",
        ynab_squash_split_flag="blue",
    )


class _FakeSheetsService:
    def __init__(self, values: list[list[str]]) -> None:
        self._values = values
        self.get_request: dict[str, Any] | None = None

    def spreadsheets(self) -> _FakeSheetsService:
        return self

    def values(self) -> _FakeSheetsService:
        return self

    def get(self, **kwargs: Any) -> _FakeSheetsService:
        self.get_request = kwargs
        return self

    def execute(self) -> dict[str, list[list[str]]]:
        return {"values": self._values}
