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
    build_receipt_candidates,
    find_ineligible_whole_split_parent_ids,
    match_receipts,
    parse_receipt_files,
    read_audit_entries,
    run,
    unknown_receipt_association_source_ids,
)
from ynab2sheets.sync import (
    AUDIT_HEADERS,
    IGNORED_RECEIPT_STATUS,
    NO_RECEIPT_STATUS,
    ReceiptAssociation,
)


def test_build_receipt_candidates_keeps_split_children_and_adds_parent_candidate() -> (
    None
):
    entries = (
        _audit_entry(
            "split-main",
            "split-parent",
            "2026-09-02",
            "Main Child Payee",
            -10,
            is_split=True,
            parent_payee="Home Depot",
            parent_amount=-30,
        ),
        _audit_entry(
            "split-unit-1",
            "split-parent",
            "2026-09-02",
            "Unit Child Payee",
            -20,
            is_split=True,
            parent_payee="Home Depot",
            parent_amount=-30,
        ),
        _audit_entry("income", "income", "2026-09-02", "Tenant", 1000),
    )

    transactions, invalid = build_receipt_candidates(entries, 2026)

    assert transactions == (
        AuditTransaction(
            "split-parent",
            ("split-main",),
            date(2026, 9, 2),
            "Main Child Payee",
            "mainchildpayee",
            Decimal(10),
            False,
        ),
        AuditTransaction(
            "split-parent",
            ("split-unit-1",),
            date(2026, 9, 2),
            "Unit Child Payee",
            "unitchildpayee",
            Decimal(20),
            False,
        ),
        AuditTransaction(
            "split-parent",
            ("split-main", "split-unit-1"),
            date(2026, 9, 2),
            "Home Depot",
            "homedepot",
            Decimal(30),
            True,
        ),
    )
    assert invalid == ()


def test_match_receipts_matches_parent_total_and_covers_every_split_child() -> None:
    entries = (
        _audit_entry(
            "split-main",
            "split-parent",
            "2026-09-02",
            "Main Child Payee",
            -10,
            is_split=True,
            parent_payee="Home Depot",
            parent_amount=-30,
        ),
        _audit_entry(
            "split-unit-1",
            "split-parent",
            "2026-09-02",
            "Unit Child Payee",
            -20,
            is_split=True,
            parent_payee="Home Depot",
            parent_amount=-30,
        ),
    )
    candidates, invalid = build_receipt_candidates(entries, 2026)
    receipt = _receipt("receipt", "2026-09-01 - Home Depot - 30.00 - nails.pdf")

    report = match_receipts((receipt,), candidates, 3)

    assert invalid == ()
    assert len(report.matches) == 1
    assert report.matches[0].transaction.source_ids == ("split-main", "split-unit-1")
    assert report.matches[0].transaction.is_parent_candidate is True
    assert report.unmatched_transactions == ()


def test_build_receipt_candidates_silently_skips_ineligible_whole_split_match() -> (
    None
):
    entries = (
        _audit_entry(
            "included-child",
            "split-parent",
            "2026-09-02",
            "Child Payee",
            -10,
            is_split=True,
            parent_payee="Home Depot",
            parent_amount=-30,
        ),
    )
    ynab_transactions = (
        {
            "id": "split-parent",
            "subtransactions": [
                {"id": "included-child", "deleted": False},
                {"id": "ignored-child", "deleted": False},
            ],
        },
    )

    ineligible_parent_ids = find_ineligible_whole_split_parent_ids(
        entries, ynab_transactions
    )
    candidates, invalid = build_receipt_candidates(
        entries,
        2026,
        whole_split_ineligible_parent_ids=ineligible_parent_ids,
    )

    assert ineligible_parent_ids == frozenset({"split-parent"})
    assert [candidate.source_ids for candidate in candidates] == [
        ("included-child",),
    ]
    assert invalid == ()


def test_build_receipt_candidates_silently_skips_split_without_parent_payee() -> (
    None
):
    entries = (
        _audit_entry(
            "first-child",
            "split-parent",
            "2026-09-02",
            "First Child Payee",
            -10,
            is_split=True,
            parent_amount=-30,
        ),
        _audit_entry(
            "second-child",
            "split-parent",
            "2026-09-02",
            "Second Child Payee",
            -20,
            is_split=True,
            parent_amount=-30,
        ),
    )

    candidates, invalid = build_receipt_candidates(entries, 2026)

    assert [candidate.source_ids for candidate in candidates] == [
        ("first-child",),
        ("second-child",),
    ]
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
    assert report.manually_associated_source_ids == ()
    assert report.manually_associated_receipt_file_ids == ()
    assert report.unknown_receipt_association_source_ids == ()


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


def test_match_receipts_treats_manual_associations_as_resolved() -> None:
    receipt = _receipt("receipt", "2026-09-01 - Home Depot - 30.00 - nails.pdf")
    transaction = _transaction("source", "2026-09-02", "Home Depot", 30)

    report = match_receipts(
        (receipt,),
        (transaction,),
        3,
        manually_associated_source_ids=("source",),
        manually_associated_receipt_file_ids=("receipt",),
    )

    assert report.matches == ()
    assert report.ambiguous_receipts == ()
    assert report.unmatched_receipts == ()
    assert report.unmatched_transactions == ()
    assert report.manually_associated_source_ids == ("source",)
    assert report.manually_associated_receipt_file_ids == ("receipt",)


def test_read_audit_entries_requires_the_current_audit_headers() -> None:
    row = _audit_sheet_row("source", "parent", "2026-09-02", "Home Depot", -30)
    indexes = {header: index for index, header in enumerate(AUDIT_HEADERS)}
    row[indexes["YNAB Parent Payee"]] = "Parent Payee"
    row[indexes["YNAB Parent Amount"]] = "-50"
    row[indexes["Is Split"]] = True
    service = _FakeSheetsService(
        [
            list(AUDIT_HEADERS),
            row,
        ]
    )

    entries = read_audit_entries(service, "spreadsheet-id", "Audit")

    assert entries == (
        _audit_entry(
            "source",
            "parent",
            "2026-09-02",
            "Home Depot",
            -30,
            is_split=True,
            parent_payee="Parent Payee",
            parent_amount=-50,
        ),
    )
    assert service.get_request == {
        "spreadsheetId": "spreadsheet-id",
        "range": "'Audit'!A:V",
        "majorDimension": "ROWS",
        "valueRenderOption": "UNFORMATTED_VALUE",
    }


def test_unknown_receipt_association_source_ids_ignores_known_and_duplicate_ids() -> (
    None
):
    audit_entries = (
        _audit_entry("known-source", "parent", "2026-09-02", "Home Depot", -30),
    )

    unknown_ids = unknown_receipt_association_source_ids(
        ("known-source", "unknown-source", "unknown-source"), audit_entries
    )

    assert unknown_ids == ("unknown-source",)


def test_run_reports_a_match_without_writing_to_google(tmp_path: Path) -> None:
    messages: list[str] = []
    audit_entries = (_audit_entry("source", "parent", "2026-09-02", "Home Depot", -30),)

    result = run(
        argparse.Namespace(year=2026, settings=_settings(tmp_path)),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        audit_reader=lambda _service, _spreadsheet, _sheet: audit_entries,
        receipt_association_reader=lambda _service, _spreadsheet, _sheet: (
            ReceiptAssociation("unknown-source", "https://example.test/unknown"),
        ),
        drive_file_lister=lambda _service, _folder: {
            "receipt": "2026-09-01 - Home Depot - 30.00 - nails.pdf"
        },
    )

    assert result == 0
    assert messages[:2] == ["Receipt matching report for 2026:", "Matched: 1"]
    assert (
        "MATCH: 2026-09-01 - Home Depot - 30.00 - nails.pdf -> parent "
        "($30.00, 1 day(s) apart)"
    ) not in messages
    assert (
        "MATCH: 2026-09-01 - Home Depot - 30.00 - nails.pdf -> "
        "source ID(s) source ($30.00, 1 day(s) apart)"
    ) in messages
    assert "Unknown Receipt Associations source IDs: 1" in messages
    assert "UNKNOWN RECEIPT ASSOCIATION SOURCE ID: unknown-source" in messages


def test_run_reports_manual_associations_without_unmatched_noise(tmp_path: Path) -> None:
    messages: list[str] = []
    audit_entries = (
        _audit_entry("source", "parent", "2026-09-02", "Home Depot", -30),
    )

    result = run(
        argparse.Namespace(year=2026, settings=_settings(tmp_path)),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        audit_reader=lambda _service, _spreadsheet, _sheet: audit_entries,
        receipt_association_reader=lambda _service, _spreadsheet, _sheet: (
            ReceiptAssociation(
                "source",
                "https://drive.google.com/file/d/receipt/view",
            ),
        ),
        drive_file_lister=lambda _service, _folder: {
            "receipt": "2026-09-01 - Home Depot - 30.00 - nails.pdf"
        },
    )

    assert result == 0
    assert "Matched: 0" in messages
    assert "Unmatched receipts: 0" in messages
    assert "Unmatched Audit transactions: 0" in messages
    assert "Manual receipt resolutions: 1 source rows; 1 receipt files" in messages


def test_run_warns_when_no_receipt_has_a_unique_match(tmp_path: Path) -> None:
    messages: list[str] = []
    audit_entries = (
        _audit_entry("source", "parent", "2026-09-02", "Home Depot", -30),
    )

    result = run(
        argparse.Namespace(year=2026, settings=_settings(tmp_path)),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        audit_reader=lambda _service, _spreadsheet, _sheet: audit_entries,
        receipt_association_reader=lambda _service, _spreadsheet, _sheet: (
            ReceiptAssociation("source", "", NO_RECEIPT_STATUS),
        ),
        drive_file_lister=lambda _service, _folder: {
            "receipt": "2026-09-01 - Home Depot - 30.00 - nails.pdf"
        },
    )

    assert result == 0
    assert (
        "WARNING: Receipt Associations overrides an automatic receipt match for "
        "YNAB source ID(s) source: '2026-09-01 - Home Depot - 30.00 - nails.pdf'."
    ) in messages


def test_run_does_not_warn_when_another_association_reserves_the_receipt(
    tmp_path: Path,
) -> None:
    messages: list[str] = []
    audit_entries = (
        _audit_entry("overridden", "overridden", "2026-09-02", "Home Depot", -30),
        _audit_entry("other", "other", "2026-09-02", "Other Payee", -10),
    )

    result = run(
        argparse.Namespace(year=2026, settings=_settings(tmp_path)),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        audit_reader=lambda _service, _spreadsheet, _sheet: audit_entries,
        receipt_association_reader=lambda _service, _spreadsheet, _sheet: (
            ReceiptAssociation("overridden", "", NO_RECEIPT_STATUS),
            ReceiptAssociation(
                "other", "https://drive.google.com/file/d/receipt/view"
            ),
        ),
        drive_file_lister=lambda _service, _folder: {
            "receipt": "2026-09-01 - Home Depot - 30.00 - nails.pdf"
        },
    )

    assert result == 0
    assert not [message for message in messages if message.startswith("WARNING:")]


def test_run_uses_ynab_split_structure_to_skip_partial_whole_split_match(
    tmp_path: Path,
) -> None:
    messages: list[str] = []
    audit_entries = (
        _audit_entry(
            "included-child",
            "split-parent",
            "2026-09-02",
            "Child Payee",
            -10,
            is_split=True,
            parent_payee="Home Depot",
            parent_amount=-30,
        ),
    )

    result = run(
        argparse.Namespace(year=2026, settings=_settings(tmp_path)),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        audit_reader=lambda _service, _spreadsheet, _sheet: audit_entries,
        receipt_association_reader=lambda _service, _spreadsheet, _sheet: (),
        drive_file_lister=lambda _service, _folder: {
            "receipt": "2026-09-01 - Home Depot - 30.00 - nails.pdf"
        },
        ynab_transaction_reader=lambda _settings: (
            {
                "id": "split-parent",
                "subtransactions": [
                    {"id": "included-child", "deleted": False},
                    {"id": "ignored-child", "deleted": False},
                ],
            },
        ),
    )

    assert result == 0
    assert not any(message.startswith("MATCH SPLIT:") for message in messages)
    assert not any(message.startswith("UNUSABLE TRANSACTION:") for message in messages)


def test_run_does_not_report_receipt_association_ignored_source(
    tmp_path: Path,
) -> None:
    messages: list[str] = []
    audit_entries = (
        _audit_entry("source", "parent", "2026-09-02", "Home Depot", -30),
    )

    result = run(
        argparse.Namespace(year=2026, settings=_settings(tmp_path)),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        audit_reader=lambda _service, _spreadsheet, _sheet: audit_entries,
        receipt_association_reader=lambda _service, _spreadsheet, _sheet: (
            ReceiptAssociation("source", "", IGNORED_RECEIPT_STATUS),
        ),
        drive_file_lister=lambda _service, _folder: {},
    )

    assert result == 0
    assert "Unmatched Audit transactions: 0" in messages
    assert "Ignored Receipt Association source IDs: 1" in messages
    assert "Unknown Receipt Associations source IDs: 0" in messages


def _audit_entry(
    source_id: str,
    parent_id: str,
    transaction_date: str,
    payee: str,
    amount: int,
    *,
    is_split: bool = False,
    parent_payee: str = "",
    parent_amount: int | None = None,
) -> AuditEntry:
    return AuditEntry(
        source_id,
        parent_id,
        date.fromisoformat(transaction_date),
        payee,
        Decimal(amount),
        is_split,
        parent_payee,
        Decimal(parent_amount) if parent_amount is not None else None,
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
        (parent_id,),
        date.fromisoformat(transaction_date),
        payee,
        "".join(character for character in payee.casefold() if character.isalnum()),
        Decimal(amount),
        False,
    )


def _audit_sheet_row(
    source_id: str, parent_id: str, transaction_date: str, payee: str, amount: int
) -> list[str]:
    values = [""] * len(AUDIT_HEADERS)
    indexes = {header: index for index, header in enumerate(AUDIT_HEADERS)}
    values[indexes["YNAB Source ID"]] = source_id
    values[indexes["YNAB Parent Transaction ID"]] = parent_id
    values[indexes["Date"]] = transaction_date
    values[indexes["Payee"]] = payee
    values[indexes["Amount"]] = str(amount)
    values[indexes["Is Split"]] = "false"
    return values


def _settings(tmp_path: Path) -> AppConfig:
    return AppConfig(
        credentials_path=tmp_path / "client.json",
        token_path=tmp_path / "google-token.json",
        spreadsheet_id="spreadsheet-id",
        intake_folder_id="intake-folder-id",
        receipt_folder_ids={"2026": "receipts-folder-id"},
        ynab_access_token_path=tmp_path / "ynab-token.txt",
        ynab_budget_id="budget-id",
        ynab_category_group_prefix="🏠 10 Irene > ",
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
