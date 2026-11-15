from __future__ import annotations

import argparse
import logging
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ynab2sheets.config import AppConfig
from ynab2sheets.sync import (
    ACCOUNTANT_VIEW_HEADERS,
    ACCOUNTANT_VIEW_STATUS_IGNORED,
    ACCOUNTANT_VIEW_STATUS_INCLUDED,
    ACCOUNTANT_VIEW_STATUS_NEEDS_TENANCY,
    ANNOTATIONS_HEADERS,
    AUDIT_HEADERS,
    IGNORED_RECEIPT_STATUS,
    LINKED_RECEIPT_STATUS,
    MANUAL_ENTRIES_HEADERS,
    MISSING_RECEIPT_STATUS,
    NO_RECEIPT_STATUS,
    RECEIPT_ASSOCIATIONS_HEADERS,
    SQUASHED_HEADERS,
    TENANCIES_HEADERS,
    AccountantRow,
    Annotation,
    AuditRow,
    ConfiguredExclusion,
    ReceiptAssociation,
    Tenancy,
    accountant_view_values,
    add_arguments,
    apply_receipt_association_exclusions,
    apply_receipt_urls,
    audit_sheet_values,
    build_annotations,
    initialize_manual_entries_sheet,
    initialize_receipt_associations_sheet,
    initialize_squashed_sheet,
    initialize_tenancies_sheet,
    merge_accountant_rows,
    prepare_accountant_rows,
    prepare_audit_rows,
    read_annotations_sheet,
    read_manual_entries_sheet,
    read_receipt_associations_sheet,
    read_squashed_parent_ids_sheet,
    read_tenancies_sheet,
    rebuild_audit_sheet,
    run,
)
from ynab2sheets.ynab import AccountInfo, CategoryInfo


def test_prepare_audit_rows_filters_and_parses_rental_transactions() -> None:
    settings = _settings()
    categories = {
        "main-hydro": CategoryInfo(
            "main-hydro", "🏠 10 Irene > Main", "Utility > Hydro > 13th"
        ),
        "unit-rent": CategoryInfo(
            "unit-rent", "🏠 10 Irene > Unit 01", "Income > Rent"
        ),
        "personal": CategoryInfo("personal", "Personal", "Food > Groceries"),
        "invalid-group": CategoryInfo(
            "invalid-group", "🏠 10 Irene > Unit 99", "Utility > Hydro"
        ),
    }
    transactions = [
        _transaction("hydro", category_id="main-hydro", amount=-91430),
        _transaction("unapproved", approved=False, category_id="main-hydro"),
        _transaction("uncleared", cleared="uncleared", category_id="main-hydro"),
        _transaction("ignored", flag_color="red", category_id="main-hydro"),
        _transaction(
            "transfer", transfer_account_id="account-id", category_id="main-hydro"
        ),
        _transaction("personal", category_id="personal"),
        _transaction("uncategorized", category_id=None),
        _transaction("invalid-group", category_id="invalid-group"),
        {
            **_transaction("split", flag_color="blue", amount=-150000),
            "subtransactions": [
                {
                    "id": "split-01",
                    "amount": -75000,
                    "category_id": "unit-rent",
                    "payee_name": None,
                    "memo": None,
                    "transfer_account_id": None,
                    "deleted": False,
                },
                {
                    "id": "split-02",
                    "amount": -75000,
                    "category_id": "main-hydro",
                    "payee_name": "Child Payee",
                    "memo": "Child memo",
                    "transfer_account_id": None,
                    "deleted": False,
                },
            ],
        },
    ]

    preparation = prepare_audit_rows(
        transactions,
        categories,
        _accounts(),
        (),
        settings,
        squash_parent_ids=("split",),
    )

    assert len(preparation.audit_rows) == 4
    hydro, red_flagged, split_01, split_02 = preparation.audit_rows
    assert hydro.transaction_date == date(2026, 9, 22)
    assert hydro.unit == "Main"
    assert hydro.type_1 == "Utility"
    assert hydro.type_2 == "Hydro"
    assert hydro.amount == Decimal("-91.43")
    assert hydro.transaction_type == "Credit"
    assert hydro.account_name == "T-BMO MC"
    assert hydro.account_type == "creditCard"
    assert red_flagged.source_id == "ignored"
    assert split_01.parent_transaction_id == "split"
    assert split_01.source_id == "split-01"
    assert split_01.parent_payee == "Test Payee"
    assert split_01.parent_amount == Decimal(-150)
    assert split_01.unit == "1"
    assert split_01.payee == "Test Payee"
    assert split_01.memo == "Parent memo"
    assert split_01.is_split is True
    assert split_01.squash_split is True
    assert split_02.payee == "Child Payee"
    assert split_02.memo == "Child memo"
    assert split_02.parent_payee == "Test Payee"
    assert split_02.parent_amount == Decimal(-150)
    assert preparation.report.skipped_unapproved == 1
    assert preparation.report.skipped_uncleared == 1
    assert preparation.report.skipped_transfers == 1
    assert preparation.report.skipped_non_rental == 1
    assert preparation.report.skipped_uncategorized == 1
    assert preparation.report.validation_issues == (
        "invalid-group: invalid rental group '🏠 10 Irene > Unit 99'",
    )


def test_prepare_audit_rows_accepts_a_single_type_category() -> None:
    settings = _settings()
    categories = {
        "losses": CategoryInfo("losses", "🏠 10 Irene > Main", "Losses")
    }

    preparation = prepare_audit_rows(
        [_transaction("loss", category_id="losses")],
        categories,
        _accounts(),
        (),
        settings,
    )

    assert preparation.audit_rows[0].type_1 == "Losses"
    assert preparation.audit_rows[0].type_2 == ""
    assert preparation.report.validation_issues == ()


def test_prepare_audit_rows_uses_the_squashed_tab_not_ynab_flags() -> None:
    categories = {
        "hydro": CategoryInfo("hydro", "🏠 10 Irene > Main", "Utility > Hydro")
    }
    transactions = [
        {
            **_transaction("blue-flagged", flag_color="blue"),
            "subtransactions": [_subtransaction("blue-child", "hydro")],
        },
        {
            **_transaction("instructed", flag_color=None),
            "subtransactions": [_subtransaction("instructed-child", "hydro")],
        },
    ]

    preparation = prepare_audit_rows(
        transactions,
        categories,
        _accounts(),
        (),
        _settings(),
        squash_parent_ids=("instructed",),
    )

    assert [(row.parent_transaction_id, row.squash_split) for row in preparation.audit_rows] == [
        ("blue-flagged", False),
        ("instructed", True),
    ]


def test_prepare_audit_rows_keeps_ignored_split_child_out_of_accountant_view() -> None:
    categories = {
        "main-hydro": CategoryInfo(
            "main-hydro", "🏠 10 Irene > Main", "Utility > Hydro"
        )
    }
    transactions = [
        {
            **_transaction("split", amount=-30000, payee_name="Home Depot"),
            "subtransactions": [
                _subtransaction("included-child", "main-hydro", amount=-10000),
                _subtransaction("ignored-child", "main-hydro", amount=-20000),
            ],
        }
    ]

    preparation = prepare_audit_rows(
        transactions,
        categories,
        _accounts(),
        (),
        _settings(),
        ("ignored-child",),
    )

    assert [row.source_id for row in preparation.audit_rows] == [
        "included-child",
        "ignored-child",
    ]
    assert preparation.audit_rows[1].accountant_view_status == (
        ACCOUNTANT_VIEW_STATUS_IGNORED
    )
    assert preparation.whole_split_ineligible_parent_ids == frozenset({"split"})


def test_prepare_audit_rows_skips_configured_category_groups_and_ready_to_assign_payees() -> None:
    categories = {
        "main-hydro": CategoryInfo(
            "main-hydro", "🏠 10 Irene > Main", "Utility > Hydro"
        ),
        "other-hydro": CategoryInfo(
            "other-hydro", "🏠 Other Property > Main", "Utility > Hydro"
        ),
    }
    settings = _settings(
        ynab_ignore_category_group_prefixes=("🏠 Other Property > ",),
        ynab_ignore_ready_to_assign_payee_ids=("other-property-payee-id",),
    )
    transactions = [
        _transaction(
            "category-coded-expense",
            category_id="main-hydro",
            payee_id="other-property-payee-id",
        ),
        _transaction(
            "ready-to-assign-ignored",
            amount=1000,
            category_id=None,
            category_name="Inflow: Ready to Assign",
            payee_id="other-property-payee-id",
        ),
        _transaction("category-ignored", category_id="other-hydro"),
        {
            **_transaction("split", category_id=None, payee_id="parent-payee-id"),
            "subtransactions": [
                _subtransaction("split-other", "other-hydro"),
                _subtransaction("split-keep", "main-hydro"),
            ],
        },
    ]

    preparation = prepare_audit_rows(
        transactions, categories, _accounts(), (), settings
    )

    assert [row.source_id for row in preparation.audit_rows] == [
        "category-coded-expense",
        "split-keep",
    ]
    assert preparation.report.skipped_configured_category_group_prefix == 2
    assert preparation.report.skipped_configured_ready_to_assign_payee_id == 1
    assert preparation.report.configured_exclusions == (
        ConfiguredExclusion(
            "ready-to-assign-ignored",
            "ready-to-assign-ignored",
            "Ready to Assign payee ID",
            "other-property-payee-id",
        ),
        ConfiguredExclusion(
            "category-ignored",
            "category-ignored",
            "category group prefix",
            "🏠 Other Property > ",
        ),
        ConfiguredExclusion(
            "split",
            "split-other",
            "category group prefix",
            "🏠 Other Property > ",
        ),
    )


def test_prepare_audit_rows_derives_transaction_type_from_account_type() -> None:
    categories = {
        "hydro": CategoryInfo("hydro", "🏠 10 Irene > Main", "Utility > Hydro")
    }
    transactions = [
        _transaction(
            "chequing-expense",
            account_id="chequing-id",
            amount=-1000,
            category_id="hydro",
        ),
        _transaction(
            "credit-card-income",
            account_id="credit-card-id",
            amount=1000,
            category_id="hydro",
        ),
    ]

    preparation = prepare_audit_rows(
        transactions, categories, _accounts(), (), _settings()
    )

    chequing_expense, credit_card_income = preparation.audit_rows
    assert chequing_expense.transaction_type == "Debit"
    assert credit_card_income.transaction_type == "Credit"


def test_prepare_audit_rows_includes_ready_to_assign_income_using_tenancy_history() -> None:
    transactions = [
        _transaction(
            "joe-rent",
            date="2026-08-01",
            amount=1500000,
            account_id="chequing-id",
            payee_name="Joe Blow",
            category_id=None,
            category_name="Inflow: Ready to Assign",
        ),
        _transaction(
            "betty-rent",
            date="2026-09-01",
            amount=1600000,
            account_id="chequing-id",
            payee_name="Betty Boop",
            category_id=None,
            category_name="Inflow: Ready to Assign",
        ),
    ]
    tenancies = (
        Tenancy("Joe Blow", "1", date(2025, 1, 1), date(2026, 8, 31)),
        Tenancy("Betty Boop", "1", date(2026, 9, 1), None),
    )

    preparation = prepare_audit_rows(
        transactions, {}, _accounts(), tenancies, _settings()
    )

    joe_rent, betty_rent = preparation.audit_rows
    assert joe_rent.unit == "1"
    assert joe_rent.payee == "Joe Blow"
    assert joe_rent.type_1 == "Income"
    assert joe_rent.type_2 == ""
    assert joe_rent.amount == Decimal(1500)
    assert joe_rent.memo == "Parent memo"
    assert joe_rent.category_name == "Inflow: Ready to Assign"
    assert betty_rent.unit == "1"
    assert betty_rent.payee == "Betty Boop"
    assert preparation.report.validation_issues == ()


def test_prepare_audit_rows_treats_configured_category_ids_as_ready_to_assign() -> None:
    transaction = _transaction(
        "contingency-inflow",
        amount=1500000,
        account_id="chequing-id",
        payee_name="Joe Blow",
        category_id="contingency-category-id",
        category_name="Contingency (renamed)",
    )
    tenancies = (Tenancy("Joe Blow", "1", date(2025, 1, 1), None),)
    settings = _settings(
        ynab_ready_to_assign_category_ids=("contingency-category-id",)
    )

    preparation = prepare_audit_rows(
        [transaction], {}, _accounts(), tenancies, settings
    )

    assert len(preparation.audit_rows) == 1
    audit_row = preparation.audit_rows[0]
    assert audit_row.unit == "1"
    assert audit_row.type_1 == "Income"
    assert audit_row.category_name == "Contingency (renamed)"
    assert audit_row.accountant_view_status == ACCOUNTANT_VIEW_STATUS_INCLUDED
    assert preparation.report.validation_issues == ()


def test_prepare_audit_rows_keeps_ready_to_assign_income_without_tenancy_in_audit() -> None:
    transaction = _transaction(
        "unmapped-rent",
        amount=1500000,
        account_id="chequing-id",
        payee_name="Joe Blow",
        category_id=None,
        category_name="Inflow: Ready to Assign",
    )

    preparation = prepare_audit_rows(
        [transaction], {}, _accounts(), (), _settings()
    )

    assert len(preparation.audit_rows) == 1
    audit_row = preparation.audit_rows[0]
    assert audit_row.unit == ""
    assert audit_row.type_1 == "Income"
    assert audit_row.accountant_view_status == ACCOUNTANT_VIEW_STATUS_NEEDS_TENANCY
    accountant_rows, accountant_issues = prepare_accountant_rows(
        preparation.audit_rows, {}
    )
    assert accountant_rows == ()
    assert accountant_issues == ()
    assert preparation.report.unmatched_tenant_inflows == 1
    assert preparation.report.validation_issues == (
        "unmapped-rent: no tenancy for payee 'Joe Blow' on 2026-09-22",
    )


def test_prepare_audit_rows_keeps_ignored_zero_ready_to_assign_inflow() -> None:
    transaction = _transaction(
        "unmapped-rent",
        amount=0,
        account_id="chequing-id",
        category_id=None,
        category_name="Inflow: Ready to Assign",
        payee_name="TD Bank",
    )

    preparation = prepare_audit_rows(
        [transaction], {}, _accounts(), (), _settings(), ("unmapped-rent",)
    )

    assert len(preparation.audit_rows) == 1
    assert preparation.audit_rows[0].accountant_view_status == (
        ACCOUNTANT_VIEW_STATUS_IGNORED
    )
    assert preparation.audit_rows[0].amount == Decimal(0)
    assert preparation.report.validation_issues == ()


def test_prepare_audit_rows_reports_date_and_amount_for_nonpositive_inflow() -> None:
    transaction = _transaction(
        "nonpositive-inflow",
        amount=-1250,
        account_id="chequing-id",
        category_id=None,
        category_name="Inflow: Ready to Assign",
    )

    preparation = prepare_audit_rows(
        [transaction], {}, _accounts(), (), _settings()
    )

    assert preparation.audit_rows == ()
    expected_issue = (
        "nonpositive-inflow: Ready to Assign inflow on 2026-09-22 is -$1.25; "
        "it must be positive"
    )
    assert preparation.report.validation_issues == (expected_issue,)


def test_prepare_audit_rows_ignores_non_rental_mortgage_activity() -> None:
    categories = {
        "personal": CategoryInfo("personal", "Personal", "Food > Groceries")
    }
    accounts = {
        **_accounts(),
        "mortgage-id": AccountInfo("mortgage-id", "Mortgage", "mortgage"),
    }

    preparation = prepare_audit_rows(
        [_transaction("mortgage", account_id="mortgage-id", category_id="personal")],
        categories,
        accounts,
        (),
        _settings(),
    )

    assert preparation.audit_rows == ()
    assert preparation.report.skipped_non_rental == 1
    assert preparation.report.validation_issues == ()


def test_sync_arguments_default_to_preview() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    assert parser.parse_args([]).apply is False
    assert parser.parse_args(["--apply"]).apply is True


def test_run_preflight_keeps_ignored_association_in_audit_without_sheet_changes(
    tmp_path: Path,
) -> None:
    token_path = tmp_path / "ynab-token.txt"
    token_path.write_text("test-token\n", encoding="utf-8")
    settings = _settings(ynab_access_token_path=token_path)
    messages: list[str] = []
    google_calls: list[tuple[Path, Path]] = []
    tenancy_reads: list[tuple[Any, str, str]] = []
    sheets_service = object()

    class FakeClient:
        def fetch_categories(self, plan_id: str) -> dict[str, CategoryInfo]:
            assert plan_id == "budget-id"
            return {
                "hydro": CategoryInfo(
                    "hydro", "🏠 10 Irene > Main", "Utility > Hydro"
                )
            }

        def fetch_accounts(self, plan_id: str) -> dict[str, AccountInfo]:
            assert plan_id == "budget-id"
            return _accounts()

        def fetch_transactions(self, plan_id: str) -> list[Mapping[str, Any]]:
            assert plan_id == "budget-id"
            return [
                _transaction(
                    "transaction",
                    amount=1000,
                    account_id="chequing-id",
                    category_id=None,
                    category_name="Inflow: Ready to Assign",
                    payee_name="TD Bank",
                )
            ]

    result = run(
        argparse.Namespace(settings=settings),
        writer=messages.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
        google_services_factory=lambda credentials, token: _google_services(
            credentials, token, google_calls, sheets_service
        ),
        tenancy_reader=lambda service, spreadsheet, sheet: _read_tenancies(
            service, spreadsheet, sheet, tenancy_reads
        ),
        manual_entries_reader=lambda _service, _spreadsheet, _sheet: (),
        annotations_reader=lambda _service, _spreadsheet, _sheet: {},
        receipt_association_reader=lambda _service, _spreadsheet, _sheet: (
            ReceiptAssociation("transaction", "", IGNORED_RECEIPT_STATUS),
        ),
        squashed_parent_id_reader=lambda _service, _spreadsheet, _sheet: frozenset(),
        drive_file_lister=lambda _service, _folder: {},
    )

    assert result == 0
    assert google_calls == [(Path("client.json"), Path("token.json"))]
    assert tenancy_reads == [(sheets_service, "spreadsheet-id", "Tenancies")]
    assert "Eligible Audit rows: 1" in messages
    assert "Ignored Receipt Associations: 1" in messages
    assert "Receipt matching:" in messages
    assert "Automatic receipt matches: 0 (0 split; 0 source rows linked)" in messages
    assert messages[-1] == (
        "Would rebuild 'Audit' with 1 Audit rows, initialize 'Tenancies', "
        "'Manual Entries', 'Receipt Associations', and 'Squashed' if "
        "missing, refresh "
        "'Annotations', and rebuild "
        "'Accountant View' with 0 rows using 0 Tenancies rows and 0 Manual "
        "Entries rows. "
        "Add --apply to write them."
    )


def test_run_logs_configured_exclusions_when_verbose(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    token_path = tmp_path / "ynab-token.txt"
    token_path.write_text("test-token\n", encoding="utf-8")
    settings = _settings(
        ynab_access_token_path=token_path,
        ynab_ignore_category_group_prefixes=("🏠 Other Property > ",),
    )

    class FakeClient:
        def fetch_categories(self, plan_id: str) -> dict[str, CategoryInfo]:
            return {
                "other-hydro": CategoryInfo(
                    "other-hydro", "🏠 Other Property > Main", "Utility > Hydro"
                )
            }

        def fetch_accounts(self, plan_id: str) -> dict[str, AccountInfo]:
            return _accounts()

        def fetch_transactions(self, plan_id: str) -> list[Mapping[str, Any]]:
            return [_transaction("other-transaction", category_id="other-hydro")]

    caplog.set_level(logging.INFO, logger="ynab2sheets.sync")
    run(
        argparse.Namespace(settings=settings),
        writer=lambda _: None,
        client_factory=lambda token: _fake_client(token, FakeClient()),
        google_services_factory=lambda _credentials, _token: (object(), object()),
        tenancy_reader=lambda _service, _spreadsheet, _sheet: (),
        manual_entries_reader=lambda _service, _spreadsheet, _sheet: (),
        annotations_reader=lambda _service, _spreadsheet, _sheet: {},
        receipt_association_reader=lambda _service, _spreadsheet, _sheet: (),
        squashed_parent_id_reader=lambda _service, _spreadsheet, _sheet: frozenset(),
        drive_file_lister=lambda _service, _folder: {},
    )

    assert (
        "Skipped YNAB parent transaction other-transaction "
        "(source other-transaction): category group prefix matched "
        "'🏠 Other Property > '"
    ) in caplog.messages


def test_run_apply_rebuilds_all_sync_tabs(tmp_path: Path) -> None:
    token_path = tmp_path / "ynab-token.txt"
    token_path.write_text("test-token\n", encoding="utf-8")
    settings = _settings(ynab_access_token_path=token_path)
    messages: list[str] = []
    google_calls: list[tuple[Path, Path]] = []
    audit_calls: list[tuple[Any, str, str, tuple[Any, ...]]] = []
    annotation_reads: list[tuple[Any, str, str]] = []
    tenancy_reads: list[tuple[Any, str, str]] = []
    manual_entry_reads: list[tuple[Any, str, str]] = []
    tenancy_initializations: list[tuple[Any, str, str]] = []
    manual_entry_initializations: list[tuple[Any, str, str]] = []
    receipt_associations_initializations: list[tuple[Any, str, str]] = []
    squashed_initializations: list[tuple[Any, str, str]] = []
    sheet_value_writes: list[tuple[Any, str, str, tuple[tuple[Any, ...], ...]]] = []
    manual_entry = AccountantRow(
        transaction_date=date(2026, 10, 1),
        unit="1",
        payee="Joe Blow",
        type_1="Income",
        type_2="Unpaid Rent",
        tag="",
        amount=Decimal(-500),
        receipt_urls=(),
        memo="October rent written off",
    )

    class FakeClient:
        def fetch_categories(self, plan_id: str) -> dict[str, CategoryInfo]:
            assert plan_id == "budget-id"
            return {
                "hydro": CategoryInfo(
                    "hydro", "🏠 10 Irene > Main", "Utility > Hydro"
                )
            }

        def fetch_accounts(self, plan_id: str) -> dict[str, AccountInfo]:
            assert plan_id == "budget-id"
            return _accounts()

        def fetch_transactions(self, plan_id: str) -> list[Mapping[str, Any]]:
            assert plan_id == "budget-id"
            return [_transaction("transaction", category_id="hydro")]

    sheets_service = object()

    result = run(
        argparse.Namespace(settings=settings, apply=True),
        writer=messages.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
        google_services_factory=lambda credentials, token: _google_services(
            credentials, token, google_calls, sheets_service
        ),
        audit_sheet_writer=lambda service, spreadsheet, sheet, rows: audit_calls.append(
            (service, spreadsheet, sheet, tuple(rows))
        ),
        annotations_reader=lambda service, spreadsheet, sheet: _read_annotations(
            service, spreadsheet, sheet, annotation_reads
        ),
        tenancy_reader=lambda service, spreadsheet, sheet: _read_tenancies(
            service, spreadsheet, sheet, tenancy_reads
        ),
        manual_entries_reader=lambda service, spreadsheet, sheet: _read_manual_entries(
            service, spreadsheet, sheet, manual_entry_reads, (manual_entry,)
        ),
        tenancies_sheet_initializer=lambda service, spreadsheet, sheet: _initialize_tenancies(
            service, spreadsheet, sheet, tenancy_initializations
        ),
        manual_entries_sheet_initializer=lambda service, spreadsheet, sheet: _initialize_manual_entries(
            service, spreadsheet, sheet, manual_entry_initializations
        ),
        receipt_associations_sheet_initializer=lambda service, spreadsheet, sheet: _initialize_receipt_associations(
            service, spreadsheet, sheet, receipt_associations_initializations
        ),
        squashed_parent_id_reader=lambda _service, _spreadsheet, _sheet: frozenset(),
        squashed_sheet_initializer=lambda service, spreadsheet, sheet: _initialize_squashed(
            service, spreadsheet, sheet, squashed_initializations
        ),
        receipt_association_reader=lambda _service, _spreadsheet, _sheet: (
            ReceiptAssociation("transaction", "", NO_RECEIPT_STATUS),
        ),
        drive_file_lister=lambda _service, _folder: {},
        sheet_values_writer=lambda service, spreadsheet, sheet, values: _write_values(
            service, spreadsheet, sheet, values, sheet_value_writes
        ),
    )

    assert result == 0
    assert google_calls == [(Path("client.json"), Path("token.json"))]
    assert audit_calls[0][:3] == (sheets_service, "spreadsheet-id", "Audit")
    assert audit_calls[0][3][0].source_id == "transaction"
    assert tenancy_reads == [(sheets_service, "spreadsheet-id", "Tenancies")]
    assert manual_entry_reads == [(sheets_service, "spreadsheet-id", "Manual Entries")]
    assert tenancy_initializations == [(sheets_service, "spreadsheet-id", "Tenancies")]
    assert manual_entry_initializations == [
        (sheets_service, "spreadsheet-id", "Manual Entries")
    ]
    assert receipt_associations_initializations == [
        (sheets_service, "spreadsheet-id", "Receipt Associations")
    ]
    assert squashed_initializations == [
        (sheets_service, "spreadsheet-id", "Squashed")
    ]
    assert annotation_reads == [(sheets_service, "spreadsheet-id", "Annotations")]
    assert sheet_value_writes == [
        (
            sheets_service,
            "spreadsheet-id",
            "Annotations",
            (
                tuple(ANNOTATIONS_HEADERS),
                ("transaction", "2026 unit 01 reno", "active"),
            ),
        ),
        (
            sheets_service,
            "spreadsheet-id",
            "Accountant View",
            (
                tuple(ACCOUNTANT_VIEW_HEADERS),
                (
                    "2026-10-01",
                    "1",
                    "Joe Blow",
                    "Income",
                    "Unpaid Rent",
                    "",
                    -500.0,
                    "",
                    "",
                    "October rent written off",
                ),
                (
                    "2026-09-22",
                    "Main",
                    "Test Payee",
                    "Utility",
                    "Hydro",
                    "2026 unit 01 reno",
                    -1.0,
                    "",
                    NO_RECEIPT_STATUS,
                    "Parent memo",
                ),
            ),
        ),
    ]
    assert messages[-1] == (
        "Rebuilt 'Audit' with 1 Audit rows, 'Annotations' with 1 rows, and "
        "'Accountant View' with 2 rows."
    )


def test_run_apply_uses_one_sheet_catalog_for_default_operations(
    tmp_path: Path,
) -> None:
    token_path = tmp_path / "ynab-token.txt"
    token_path.write_text("test-token\n", encoding="utf-8")
    settings = _settings(ynab_access_token_path=token_path)
    sheets_service = _FakeSheetsService(existing_sheet_names=[])

    class FakeClient:
        def fetch_categories(self, _plan_id: str) -> dict[str, CategoryInfo]:
            return {}

        def fetch_accounts(self, _plan_id: str) -> dict[str, AccountInfo]:
            return {}

        def fetch_transactions(self, _plan_id: str) -> list[Mapping[str, Any]]:
            return []

    result = run(
        argparse.Namespace(settings=settings, apply=True),
        writer=lambda _message: None,
        client_factory=lambda token: _fake_client(token, FakeClient()),
        google_services_factory=lambda _credentials, _token: (
            object(),
            sheets_service,
        ),
        drive_file_lister=lambda _service, _folder: {},
    )

    assert result == 0
    assert sheets_service.get_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "fields": "sheets(properties(title))",
        }
    ]


def test_build_annotations_only_keeps_tagged_active_and_orphaned_ids() -> None:
    audit_rows = (_audit_row("current"),)
    existing_annotations = {
        "current": Annotation("current", "2026 unit 01 reno", "active"),
        "current-source": Annotation("current-source", "child reno", "active"),
        "untagged-current": Annotation("untagged-current", "", "active"),
        "removed": Annotation("removed", "old project", "active"),
        "untagged-removed": Annotation("untagged-removed", "", "active"),
    }

    annotations = build_annotations(audit_rows, existing_annotations)

    assert annotations == (
        Annotation("current", "2026 unit 01 reno", "active"),
        Annotation("current-source", "child reno", "active"),
        Annotation("removed", "old project", "orphaned"),
    )


def test_prepare_accountant_rows_squashes_matching_categories_to_main() -> None:
    audit_rows = (
        _audit_row("ordinary", amount=Decimal(-1)),
        _audit_row(
            "squashed",
            source_id="squashed-01",
            unit="1",
            amount=Decimal(-10),
            receipt_urls=("https://example.test/shared",),
            squash_split=True,
        ),
        _audit_row(
            "squashed",
            source_id="squashed-02",
            unit="2",
            amount=Decimal(-20),
            receipt_urls=("https://example.test/shared",),
            squash_split=True,
        ),
    )

    rows, issues = prepare_accountant_rows(
        audit_rows, {"ordinary": "ordinary tag", "squashed": "project tag"}
    )

    assert issues == ()
    assert rows[0].unit == "Main"
    assert rows[0].amount == Decimal(-1)
    assert rows[0].tag == "ordinary tag"
    assert rows[1].unit == "Main"
    assert rows[1].amount == Decimal(-30)
    assert rows[1].tag == "project tag"
    assert rows[1].receipt_urls == ("https://example.test/shared",)
    assert accountant_view_values(rows)[0] == list(ACCOUNTANT_VIEW_HEADERS)


def test_prepare_accountant_rows_source_tag_overrides_parent_tag() -> None:
    audit_rows = (
        _audit_row("split", source_id="split-01", unit="1", is_split=True),
        _audit_row("split", source_id="split-02", unit="2", is_split=True),
    )

    rows, issues = prepare_accountant_rows(
        audit_rows,
        {"split": "whole project", "split-01": "unit 01 project"},
    )

    assert issues == ()
    assert [row.tag for row in rows] == ["unit 01 project", "whole project"]


def test_prepare_accountant_rows_rejects_squash_with_different_resolved_tags() -> None:
    audit_rows = (
        _audit_row(
            "split",
            source_id="split-01",
            unit="1",
            amount=Decimal(-10),
            receipt_urls=("https://example.test/shared",),
            squash_split=True,
        ),
        _audit_row(
            "split",
            source_id="split-02",
            unit="2",
            amount=Decimal(-20),
            receipt_urls=("https://example.test/shared",),
            squash_split=True,
        ),
    )

    rows, issues = prepare_accountant_rows(
        audit_rows,
        {"split": "whole project", "split-01": "unit 01 project"},
    )

    assert rows == ()
    assert issues == (
        (
            "split: cannot squash split with multiple tags: "
            "'unit 01 project', 'whole project'"
        ),
    )


def test_apply_receipt_urls_matches_a_parent_receipt_to_every_split_child() -> None:
    audit_rows = (
        _audit_row(
            "split",
            source_id="split-main",
            payee="Main child payee",
            amount=Decimal(-10),
            is_split=True,
            parent_payee="Home Depot",
            parent_amount=Decimal(-30),
        ),
        _audit_row(
            "split",
            source_id="split-unit-1",
            payee="Unit child payee",
            amount=Decimal(-20),
            is_split=True,
            parent_payee="Home Depot",
            parent_amount=Decimal(-30),
        ),
    )

    receipt_link_preparation = apply_receipt_urls(
        audit_rows,
        (ReceiptAssociation("unknown-source", "https://example.test/unknown"),),
        _settings(),
        object(),
        lambda _service, _folder: {
            "receipt-id": "2026-09-21 - Home Depot - 30.00 - nails.pdf"
        },
    )

    rows = receipt_link_preparation.audit_rows
    receipt_url = "https://drive.google.com/file/d/receipt-id/view"
    assert [row.receipt_urls for row in rows] == [(receipt_url,), (receipt_url,)]
    assert receipt_link_preparation.summary.automatic_matches == 1
    assert receipt_link_preparation.summary.automatic_split_matches == 1
    assert receipt_link_preparation.summary.automatically_linked_source_rows == 2
    assert receipt_link_preparation.summary.manual_associations_applied == 0
    assert receipt_link_preparation.summary.validation_issues == (
        "Receipt Associations has unknown YNAB source ID 'unknown-source'",
    )
    accountant_rows, accountant_issues = prepare_accountant_rows(rows, {})
    assert accountant_issues == ()
    assert [row.receipt_urls for row in accountant_rows] == [
        (receipt_url,),
        (receipt_url,),
    ]


def test_apply_receipt_urls_does_not_match_parent_receipt_to_partial_split() -> None:
    audit_rows = (
        _audit_row(
            "split",
            source_id="included-child",
            payee="Child Payee",
            amount=Decimal(-10),
            is_split=True,
            parent_payee="Home Depot",
            parent_amount=Decimal(-30),
        ),
    )

    receipt_link_preparation = apply_receipt_urls(
        audit_rows,
        (),
        _settings(),
        object(),
        lambda _service, _folder: {
            "receipt-id": "2026-09-21 - Home Depot - 30.00 - nails.pdf"
        },
        ("split",),
    )

    assert receipt_link_preparation.audit_rows[0].receipt_urls == ()
    assert receipt_link_preparation.summary.automatic_matches == 0
    assert receipt_link_preparation.summary.unusable_audit_rows == 0


def test_apply_receipt_urls_warns_when_manual_link_overrides_a_unique_match(
    caplog: pytest.LogCaptureFixture,
) -> None:
    audit_rows = (_audit_row("transaction", source_id="source"),)
    receipt_url = "https://drive.google.com/file/d/receipt-id/view"
    caplog.set_level(logging.WARNING, logger="ynab2sheets.sync")

    receipt_link_preparation = apply_receipt_urls(
        audit_rows,
        (ReceiptAssociation("source", receipt_url),),
        _settings(),
        object(),
        lambda _service, _folder: {
            "receipt-id": "2026-09-21 - Test Payee - 1.00 - receipt.pdf"
        },
    )

    assert receipt_link_preparation.audit_rows[0].receipt_urls == (receipt_url,)
    assert receipt_link_preparation.summary.manual_associations_applied == 1
    assert receipt_link_preparation.summary.automatic_matches == 0
    assert receipt_link_preparation.summary.unmatched_receipts == 0
    assert receipt_link_preparation.summary.unmatched_audit_rows == 0
    assert caplog.messages == [
        (
            "Receipt Associations overrides an automatic receipt match for YNAB "
            "source ID(s) source: '2026-09-21 - Test Payee - 1.00 - receipt.pdf'."
        )
    ]


def test_apply_receipt_urls_warns_when_no_receipt_has_a_unique_match(
    caplog: pytest.LogCaptureFixture,
) -> None:
    audit_rows = (_audit_row("transaction", source_id="source"),)
    caplog.set_level(logging.WARNING, logger="ynab2sheets.sync")

    receipt_link_preparation = apply_receipt_urls(
        audit_rows,
        (ReceiptAssociation("source", "", NO_RECEIPT_STATUS),),
        _settings(),
        object(),
        lambda _service, _folder: {
            "receipt-id": "2026-09-21 - Test Payee - 1.00 - receipt.pdf"
        },
    )

    assert receipt_link_preparation.audit_rows[0].receipt_urls == ()
    assert receipt_link_preparation.summary.manual_associations_applied == 1
    assert receipt_link_preparation.summary.automatic_matches == 0
    assert receipt_link_preparation.summary.unmatched_receipts == 0
    assert receipt_link_preparation.summary.unmatched_audit_rows == 0
    assert caplog.messages == [
        (
            "Receipt Associations overrides an automatic receipt match for YNAB "
            "source ID(s) source: '2026-09-21 - Test Payee - 1.00 - receipt.pdf'."
        )
    ]


def test_apply_receipt_urls_does_not_warn_when_another_association_reserves_receipt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    audit_rows = (
        _audit_row("overridden", source_id="overridden"),
        _audit_row("other", source_id="other", payee="Other Payee", amount=Decimal(-10)),
    )
    caplog.set_level(logging.WARNING, logger="ynab2sheets.sync")

    receipt_link_preparation = apply_receipt_urls(
        audit_rows,
        (
            ReceiptAssociation("overridden", "", NO_RECEIPT_STATUS),
            ReceiptAssociation(
                "other", "https://drive.google.com/file/d/receipt-id/view"
            ),
        ),
        _settings(),
        object(),
        lambda _service, _folder: {
            "receipt-id": "2026-09-21 - Test Payee - 1.00 - receipt.pdf"
        },
    )

    assert receipt_link_preparation.summary.automatic_matches == 0
    assert caplog.messages == []


def test_prepare_accountant_rows_labels_receipt_resolution() -> None:
    receipt_url = "https://example.test/receipt"
    audit_rows = (
        _audit_row("no-receipt", source_id="no-receipt-source"),
        _audit_row(
            "linked",
            source_id="linked-source",
            receipt_urls=(receipt_url,),
        ),
        _audit_row(
            "income",
            source_id="income-source",
            amount=Decimal(1),
        ),
        _audit_row("missing", source_id="missing-source"),
    )

    rows, issues = prepare_accountant_rows(
        audit_rows,
        {},
        ("no-receipt-source",),
    )

    assert issues == ()
    assert [row.receipt_status for row in rows] == [
        NO_RECEIPT_STATUS,
        LINKED_RECEIPT_STATUS,
        "",
        MISSING_RECEIPT_STATUS,
    ]


def test_prepare_accountant_rows_rejects_squash_with_different_receipt_statuses() -> None:
    audit_rows = (
        _audit_row(
            "split",
            source_id="no-receipt-source",
            amount=Decimal(-10),
            squash_split=True,
        ),
        _audit_row(
            "split",
            source_id="missing-source",
            amount=Decimal(-20),
            squash_split=True,
        ),
    )

    rows, issues = prepare_accountant_rows(
        audit_rows,
        {},
        ("no-receipt-source",),
    )

    assert rows == ()
    assert issues == ("split: cannot squash split with different receipt statuses",)


def test_apply_receipt_urls_excludes_ignored_audit_rows_from_diagnostics() -> None:
    audit_rows = (
        _audit_row(
            "ignored",
            accountant_view_status=ACCOUNTANT_VIEW_STATUS_IGNORED,
        ),
    )

    receipt_link_preparation = apply_receipt_urls(
        audit_rows,
        (),
        _settings(),
        object(),
        lambda _service, _folder: {},
    )

    assert receipt_link_preparation.audit_rows == audit_rows
    assert receipt_link_preparation.summary.unmatched_audit_rows == 0
    assert receipt_link_preparation.summary.unusable_audit_rows == 0


def test_apply_receipt_association_exclusions_marks_known_source_rows_ignored() -> None:
    preparation = apply_receipt_association_exclusions(
        (
            _audit_row("keep", source_id="keep-source"),
            _audit_row("ignore", source_id="ignore-source"),
        ),
        (
            ReceiptAssociation("ignore-source", "", IGNORED_RECEIPT_STATUS),
            ReceiptAssociation("unknown-source", "", IGNORED_RECEIPT_STATUS),
        ),
    )

    assert [row.source_id for row in preparation.audit_rows] == [
        "keep-source",
        "ignore-source",
    ]
    assert preparation.audit_rows[0].accountant_view_status == (
        ACCOUNTANT_VIEW_STATUS_INCLUDED
    )
    assert preparation.audit_rows[1].accountant_view_status == (
        ACCOUNTANT_VIEW_STATUS_IGNORED
    )
    assert preparation.ignored_source_ids == frozenset({"ignore-source"})
    assert preparation.validation_issues == (
        "Receipt Associations has unknown YNAB source ID 'unknown-source'",
    )


def test_apply_receipt_association_exclusions_rejects_squashed_split() -> None:
    with pytest.raises(ValueError, match="cannot mark a source ID Ignored"):
        apply_receipt_association_exclusions(
            (_audit_row("split", source_id="split-source", squash_split=True),),
            (ReceiptAssociation("split-source", "", IGNORED_RECEIPT_STATUS),),
        )


def test_prepare_accountant_rows_squashes_only_children_with_identical_receipts() -> None:
    audit_rows = (
        _audit_row(
            "squashed",
            source_id="squashed-01",
            amount=Decimal(-10),
            receipt_urls=("https://example.test/first",),
            squash_split=True,
        ),
        _audit_row(
            "squashed",
            source_id="squashed-02",
            amount=Decimal(-20),
            receipt_urls=("https://example.test/second",),
            squash_split=True,
        ),
    )

    rows, issues = prepare_accountant_rows(audit_rows, {})

    assert rows == ()
    assert issues == ("squashed: cannot squash split with different receipt URLs",)


def test_prepare_accountant_rows_orders_newest_transactions_first() -> None:
    audit_rows = (
        _audit_row("older", payee="Older", transaction_date=date(2026, 1, 1)),
        _audit_row("newer", payee="Newer", transaction_date=date(2026, 9, 22)),
        _audit_row("same-day", payee="Same day", transaction_date=date(2026, 9, 22)),
    )

    rows, issues = prepare_accountant_rows(audit_rows, {})

    assert issues == ()
    assert [row.payee for row in rows] == ["Newer", "Same day", "Older"]
    assert [row.transaction_date for row in rows] == [
        date(2026, 9, 22),
        date(2026, 9, 22),
        date(2026, 1, 1),
    ]


def test_prepare_accountant_rows_rejects_mixed_category_squashes() -> None:
    audit_rows = (
        _audit_row(
            "squashed",
            source_id="squashed-01",
            type_1="Maintenance",
            type_2="Pest control",
            squash_split=True,
        ),
        _audit_row(
            "squashed",
            source_id="squashed-02",
            type_1="Utility",
            type_2="Hydro",
            squash_split=True,
        ),
    )

    rows, issues = prepare_accountant_rows(audit_rows, {})

    assert rows == ()
    assert issues == (
        (
            "squashed: cannot squash split with multiple categories: "
            "'Maintenance > Pest control', 'Utility > Hydro'"
        ),
    )


def test_read_annotations_sheet_rejects_duplicate_transaction_ids() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Annotations"],
        annotation_values=[
            list(ANNOTATIONS_HEADERS),
            ["transaction", "first tag", "active"],
            ["transaction", "second tag", "active"],
        ],
    )

    with pytest.raises(ValueError, match="duplicate YNAB transaction ID"):
        read_annotations_sheet(service, "spreadsheet-id", "Annotations")


def test_read_annotations_sheet_returns_existing_tags() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Annotations"],
        annotation_values=[
            list(ANNOTATIONS_HEADERS),
            ["transaction", "2026 unit 01 reno", "active"],
            ["orphaned", "old project", "orphaned"],
        ],
    )

    annotations = read_annotations_sheet(service, "spreadsheet-id", "Annotations")

    assert annotations == {
        "transaction": Annotation("transaction", "2026 unit 01 reno", "active"),
        "orphaned": Annotation("orphaned", "old project", "orphaned"),
    }
    assert service.value_get_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Annotations'!A:C",
            "majorDimension": "ROWS",
        }
    ]


def test_read_annotations_sheet_accepts_legacy_parent_id_header() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Annotations"],
        annotation_values=[
            ["YNAB Parent Transaction ID", "Tag", "Status"],
            ["transaction", "2026 unit 01 reno", "active"],
        ],
    )

    annotations = read_annotations_sheet(service, "spreadsheet-id", "Annotations")

    assert annotations == {
        "transaction": Annotation("transaction", "2026 unit 01 reno", "active")
    }


def test_read_squashed_parent_ids_sheet_reads_unique_parent_ids() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Squashed"],
        squashed_parent_id_values=[
            list(SQUASHED_HEADERS),
            ["split-parent"],
            [],
            ["old-parent"],
        ],
    )

    parent_transaction_ids = read_squashed_parent_ids_sheet(
        service, "spreadsheet-id", "Squashed"
    )

    assert parent_transaction_ids == frozenset({"split-parent", "old-parent"})


def test_read_squashed_parent_ids_sheet_rejects_duplicate_ids() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Squashed"],
        squashed_parent_id_values=[
            list(SQUASHED_HEADERS),
            ["split-parent"],
            ["split-parent"],
        ],
    )

    with pytest.raises(ValueError, match="duplicate YNAB parent transaction ID"):
        read_squashed_parent_ids_sheet(service, "spreadsheet-id", "Squashed")


def test_read_manual_entries_sheet_reads_valid_rows() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Manual Entries"],
        manual_entry_values=[
            list(MANUAL_ENTRIES_HEADERS),
            [
                "2026-10-01",
                1,
                "Joe Blow",
                "Income",
                "Unpaid Rent",
                "2026 unit 01 reno",
                -500,
                "https://example.test/notice\nhttps://example.test/ledger",
                "October rent written off",
            ],
        ],
    )

    entries = read_manual_entries_sheet(service, "spreadsheet-id", "Manual Entries")

    assert entries == (
        AccountantRow(
            transaction_date=date(2026, 10, 1),
            unit="1",
            payee="Joe Blow",
            type_1="Income",
            type_2="Unpaid Rent",
            tag="2026 unit 01 reno",
            amount=Decimal(-500),
            receipt_urls=(
                "https://example.test/notice",
                "https://example.test/ledger",
            ),
            memo="October rent written off",
        ),
    )
    assert service.value_get_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Manual Entries'!A:I",
            "majorDimension": "ROWS",
            "valueRenderOption": "UNFORMATTED_VALUE",
            "dateTimeRenderOption": "FORMATTED_STRING",
        }
    ]


def test_read_manual_entries_sheet_requires_date_unit_payee_type_and_amount() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Manual Entries"],
        manual_entry_values=[
            list(MANUAL_ENTRIES_HEADERS),
            ["2026-10-01", "1", "", "Income", "Unpaid Rent", "", -500],
        ],
    )

    with pytest.raises(ValueError, match="row 2 has no Payee"):
        read_manual_entries_sheet(service, "spreadsheet-id", "Manual Entries")


def test_merge_accountant_rows_includes_manual_entries_in_date_order() -> None:
    ynab_row = AccountantRow(
        date(2026, 9, 1), "1", "Joe Blow", "Income", "Rent", "", Decimal(1000), (), ""
    )
    manual_entry = AccountantRow(
        date(2026, 10, 1),
        "1",
        "Joe Blow",
        "Income",
        "Unpaid Rent",
        "",
        Decimal(-500),
        (),
        "October rent written off",
    )

    rows = merge_accountant_rows((ynab_row,), (manual_entry,))

    assert rows == (manual_entry, ynab_row)


def test_read_tenancies_sheet_reads_historical_records() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Tenancies"],
        tenancy_values=[
            list(TENANCIES_HEADERS),
            ["Joe Blow", "01", "2025-01-01", "2026-08-31"],
            ["Betty Boop", "01", "2026-09-01", ""],
        ],
    )

    tenancies = read_tenancies_sheet(service, "spreadsheet-id", "Tenancies")

    assert tenancies == (
        Tenancy("Joe Blow", "1", date(2025, 1, 1), date(2026, 8, 31)),
        Tenancy("Betty Boop", "1", date(2026, 9, 1), None),
    )
    assert service.value_get_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Tenancies'!A:D",
            "majorDimension": "ROWS",
        }
    ]


def test_read_receipt_associations_sheet_reads_source_urls() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Receipt Associations"],
        receipt_association_values=[
            list(RECEIPT_ASSOCIATIONS_HEADERS),
            ["source-1", "https://example.test/one"],
            ["source-1", "https://example.test/two"],
            ["source-2", "", NO_RECEIPT_STATUS],
            ["source-3", "", IGNORED_RECEIPT_STATUS],
        ],
    )

    associations = read_receipt_associations_sheet(
        service, "spreadsheet-id", "Receipt Associations"
    )

    assert associations == (
        ReceiptAssociation("source-1", "https://example.test/one"),
        ReceiptAssociation("source-1", "https://example.test/two"),
        ReceiptAssociation("source-2", "", NO_RECEIPT_STATUS),
        ReceiptAssociation("source-3", "", IGNORED_RECEIPT_STATUS),
    )
    assert service.value_get_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Receipt Associations'!A:C",
            "majorDimension": "ROWS",
        }
    ]


def test_read_tenancies_sheet_normalizes_flexible_unit_values() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Tenancies"],
        tenancy_values=[
            list(TENANCIES_HEADERS),
            ["One", "1", "2026-01-01", ""],
            ["Two", "02", "2026-01-01", ""],
            ["Three", "MAIN", "2026-01-01", ""],
        ],
    )

    tenancies = read_tenancies_sheet(service, "spreadsheet-id", "Tenancies")

    assert [tenancy.unit for tenancy in tenancies] == ["1", "2", "Main"]


def test_read_tenancies_sheet_rejects_overlapping_payee_dates() -> None:
    service = _FakeSheetsService(
        existing_sheet_names=["Tenancies"],
        tenancy_values=[
            list(TENANCIES_HEADERS),
            ["Joe Blow", "01", "2026-01-01", "2026-09-01"],
            ["Joe Blow", "02", "2026-09-01", ""],
        ],
    )

    with pytest.raises(ValueError, match="overlapping tenancies"):
        read_tenancies_sheet(service, "spreadsheet-id", "Tenancies")


def test_initialize_tenancies_sheet_creates_headers_only_when_missing() -> None:
    service = _FakeSheetsService(existing_sheet_names=[])

    created = initialize_tenancies_sheet(service, "spreadsheet-id", "Tenancies")

    assert created is True
    assert service.clear_requests == []
    assert service.batch_update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "body": {
                "requests": [{"addSheet": {"properties": {"title": "Tenancies"}}}]
            },
        }
    ]
    assert service.update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Tenancies'!A1",
            "valueInputOption": "RAW",
            "body": {"majorDimension": "ROWS", "values": [list(TENANCIES_HEADERS)]},
        }
    ]


def test_initialize_tenancies_sheet_leaves_existing_human_data_untouched() -> None:
    service = _FakeSheetsService(existing_sheet_names=["Tenancies"])

    created = initialize_tenancies_sheet(service, "spreadsheet-id", "Tenancies")

    assert created is False
    assert service.batch_update_requests == []
    assert service.clear_requests == []
    assert service.update_requests == []


def test_initialize_manual_entries_sheet_creates_headers_only_when_missing() -> None:
    service = _FakeSheetsService(existing_sheet_names=[])

    created = initialize_manual_entries_sheet(
        service, "spreadsheet-id", "Manual Entries"
    )

    assert created is True
    assert service.clear_requests == []
    assert service.batch_update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "body": {
                "requests": [{"addSheet": {"properties": {"title": "Manual Entries"}}}]
            },
        }
    ]
    assert service.update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Manual Entries'!A1",
            "valueInputOption": "RAW",
            "body": {
                "majorDimension": "ROWS",
                "values": [list(MANUAL_ENTRIES_HEADERS)],
            },
        }
    ]


def test_initialize_manual_entries_sheet_leaves_existing_human_data_untouched() -> None:
    service = _FakeSheetsService(existing_sheet_names=["Manual Entries"])

    created = initialize_manual_entries_sheet(
        service, "spreadsheet-id", "Manual Entries"
    )

    assert created is False
    assert service.batch_update_requests == []
    assert service.clear_requests == []
    assert service.update_requests == []


def test_initialize_receipt_associations_sheet_creates_headers_only_when_missing() -> None:
    service = _FakeSheetsService(existing_sheet_names=[])

    created = initialize_receipt_associations_sheet(
        service, "spreadsheet-id", "Receipt Associations"
    )

    assert created is True
    assert service.clear_requests == []
    assert service.batch_update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "body": {
                "requests": [
                    {"addSheet": {"properties": {"title": "Receipt Associations"}}}
                ]
            },
        }
    ]
    assert service.update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Receipt Associations'!A1",
            "valueInputOption": "RAW",
            "body": {
                "majorDimension": "ROWS",
                "values": [list(RECEIPT_ASSOCIATIONS_HEADERS)],
            },
        }
    ]


def test_initialize_receipt_associations_sheet_leaves_existing_human_data_untouched() -> None:
    service = _FakeSheetsService(existing_sheet_names=["Receipt Associations"])

    created = initialize_receipt_associations_sheet(
        service, "spreadsheet-id", "Receipt Associations"
    )

    assert created is False
    assert service.batch_update_requests == []
    assert service.clear_requests == []
    assert service.update_requests == []


def test_initialize_squashed_sheet_creates_headers_only_when_missing() -> None:
    service = _FakeSheetsService(existing_sheet_names=[])

    created = initialize_squashed_sheet(service, "spreadsheet-id", "Squashed")

    assert created is True
    assert service.clear_requests == []
    assert service.batch_update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "body": {
                "requests": [
                    {"addSheet": {"properties": {"title": "Squashed"}}}
                ]
            },
        }
    ]
    assert service.update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Squashed'!A1",
            "valueInputOption": "RAW",
            "body": {
                "majorDimension": "ROWS",
                "values": [list(SQUASHED_HEADERS)],
            },
        }
    ]


def test_initialize_squashed_sheet_leaves_existing_data_untouched() -> None:
    service = _FakeSheetsService(existing_sheet_names=["Squashed"])

    created = initialize_squashed_sheet(service, "spreadsheet-id", "Squashed")

    assert created is False
    assert service.batch_update_requests == []
    assert service.clear_requests == []
    assert service.update_requests == []


def test_audit_sheet_values_preserve_raw_ynab_audit_data() -> None:
    categories = {
        "hydro": CategoryInfo("hydro", "🏠 10 Irene > Main", "Utility > Hydro")
    }
    preparation = prepare_audit_rows(
        [_transaction("transaction", category_id="hydro")],
        categories,
        _accounts(),
        (),
        _settings(),
    )

    values = audit_sheet_values(preparation.audit_rows)

    assert values[0] == list(AUDIT_HEADERS)
    assert values[1] == [
        "transaction",
        "transaction",
        "",
        "",
        "2026-09-22",
        "Main",
        "Test Payee",
        "Credit",
        "T-BMO MC",
        "creditCard",
        "Utility",
        "Hydro",
        -1.0,
        "Parent memo",
        "🏠 10 Irene > Main",
        "Utility > Hydro",
        "cleared",
        "",
        False,
        False,
        "",
        ACCOUNTANT_VIEW_STATUS_INCLUDED,
    ]


def test_audit_sheet_values_order_transactions_newest_first() -> None:
    values = audit_sheet_values(
        (
            _audit_row(
                "older", payee="Older", transaction_date=date(2026, 1, 1)
            ),
            _audit_row(
                "newer", payee="Newer", transaction_date=date(2026, 9, 22)
            ),
            _audit_row(
                "same-day", payee="Same day", transaction_date=date(2026, 9, 22)
            ),
        )
    )

    assert [row[6] for row in values[1:]] == ["Newer", "Same day", "Older"]
    assert [row[4] for row in values[1:]] == [
        "2026-09-22",
        "2026-09-22",
        "2026-01-01",
    ]


def test_rebuild_audit_sheet_creates_the_missing_tab_and_replaces_values() -> None:
    service = _FakeSheetsService(existing_sheet_names=[])

    rebuild_audit_sheet(service, "spreadsheet-id", "Audit", ())

    assert service.get_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "fields": "sheets(properties(title))",
        }
    ]
    assert service.batch_update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "body": {
                "requests": [{"addSheet": {"properties": {"title": "Audit"}}}]
            },
        }
    ]
    assert service.clear_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Audit'",
            "body": {},
        }
    ]
    assert service.update_requests == [
        {
            "spreadsheetId": "spreadsheet-id",
            "range": "'Audit'!A1",
            "valueInputOption": "RAW",
            "body": {"majorDimension": "ROWS", "values": [list(AUDIT_HEADERS)]},
        }
    ]


def test_rebuild_audit_sheet_reuses_an_existing_audit_tab() -> None:
    service = _FakeSheetsService(existing_sheet_names=["Ledger", "Audit"])

    rebuild_audit_sheet(service, "spreadsheet-id", "Audit", ())

    assert service.batch_update_requests == []
    assert len(service.clear_requests) == 1
    assert len(service.update_requests) == 1


def test_prepare_audit_rows_reports_unknown_and_unsupported_accounts() -> None:
    categories = {
        "hydro": CategoryInfo("hydro", "🏠 10 Irene > Main", "Utility > Hydro")
    }
    transactions = [
        _transaction("unknown", account_id="not-in-accounts", category_id="hydro"),
        _transaction(
            "unsupported",
            account_id="loan-id",
            category_id="hydro",
        ),
    ]
    accounts = {
        **_accounts(),
        "loan-id": AccountInfo("loan-id", "Mortgage", "mortgage"),
    }

    preparation = prepare_audit_rows(
        transactions, categories, accounts, (), _settings()
    )

    assert preparation.audit_rows == ()
    assert preparation.report.validation_issues == (
        "unknown: unknown account ID not-in-accounts",
        "unsupported: unsupported account type 'mortgage'",
    )


def _settings(**overrides: Any) -> AppConfig:
    values: dict[str, Any] = {
        "credentials_path": Path("client.json"),
        "token_path": Path("token.json"),
        "spreadsheet_id": "spreadsheet-id",
        "intake_folder_id": "intake-folder-id",
        "receipt_folder_ids": {"2026": "receipts-folder-id"},
        "ynab_access_token_path": Path("ynab-token.txt"),
        "ynab_budget_id": "budget-id",
        "ynab_category_group_prefix": "🏠 10 Irene > ",
    }
    values.update(overrides)
    return AppConfig(**values)


def _transaction(transaction_id: str, **overrides: Any) -> Mapping[str, Any]:
    transaction: dict[str, Any] = {
        "id": transaction_id,
        "date": "2026-09-22",
        "amount": -1000,
        "memo": "Parent memo",
        "cleared": "cleared",
        "approved": True,
        "flag_color": None,
        "account_id": "credit-card-id",
        "account_name": "Credit Card",
        "payee_id": None,
        "payee_name": "Test Payee",
        "category_id": "main-hydro",
        "category_name": "Utility > Hydro",
        "transfer_account_id": None,
        "deleted": False,
        "subtransactions": [],
    }
    transaction.update(overrides)
    return transaction


def _subtransaction(
    transaction_id: str, category_id: str, **overrides: Any
) -> Mapping[str, Any]:
    transaction: dict[str, Any] = {
        "id": transaction_id,
        "amount": -1000,
        "category_id": category_id,
        "payee_id": None,
        "payee_name": None,
        "memo": None,
        "transfer_account_id": None,
        "deleted": False,
    }
    transaction.update(overrides)
    return transaction


def _audit_row(parent_transaction_id: str, **overrides: Any) -> AuditRow:
    values: dict[str, Any] = {
        "source_id": f"{parent_transaction_id}-source",
        "parent_transaction_id": parent_transaction_id,
        "parent_payee": "",
        "parent_amount": None,
        "transaction_date": date(2026, 9, 22),
        "unit": "Main",
        "payee": "Test Payee",
        "transaction_type": "Credit",
        "type_1": "Utility",
        "type_2": "Hydro",
        "amount": Decimal(-1),
        "memo": "Parent memo",
        "account_name": "T-BMO MC",
        "account_type": "creditCard",
        "category_group_name": "🏠 10 Irene > Main",
        "category_name": "Utility > Hydro",
        "cleared": "cleared",
        "flag_color": None,
        "is_split": False,
        "squash_split": False,
        "receipt_urls": (),
        "accountant_view_status": ACCOUNTANT_VIEW_STATUS_INCLUDED,
    }
    values.update(overrides)
    if values["squash_split"]:
        values["is_split"] = True
    return AuditRow(**values)


def _accounts() -> dict[str, AccountInfo]:
    return {
        "chequing-id": AccountInfo("chequing-id", "Property Chequing", "checking"),
        "credit-card-id": AccountInfo("credit-card-id", "T-BMO MC", "creditCard"),
    }


def _google_services(
    credentials_path: Path,
    token_path: Path,
    calls: list[tuple[Path, Path]],
    sheets_service: Any,
) -> tuple[Any, Any]:
    calls.append((credentials_path, token_path))
    return object(), sheets_service


def _read_annotations(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    calls: list[tuple[Any, str, str]],
) -> Mapping[str, Annotation]:
    calls.append((service, spreadsheet_id, sheet_name))
    return {
        "transaction": Annotation("transaction", "2026 unit 01 reno", "active")
    }


def _read_manual_entries(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    calls: list[tuple[Any, str, str]],
    entries: Sequence[AccountantRow] = (),
) -> Sequence[AccountantRow]:
    calls.append((service, spreadsheet_id, sheet_name))
    return entries


def _read_tenancies(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    calls: list[tuple[Any, str, str]],
) -> Sequence[Tenancy]:
    calls.append((service, spreadsheet_id, sheet_name))
    return ()


def _initialize_tenancies(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    calls: list[tuple[Any, str, str]],
) -> bool:
    calls.append((service, spreadsheet_id, sheet_name))
    return False


def _initialize_manual_entries(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    calls: list[tuple[Any, str, str]],
) -> bool:
    calls.append((service, spreadsheet_id, sheet_name))
    return False


def _initialize_receipt_associations(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    calls: list[tuple[Any, str, str]],
) -> bool:
    calls.append((service, spreadsheet_id, sheet_name))
    return False


def _initialize_squashed(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    calls: list[tuple[Any, str, str]],
) -> bool:
    calls.append((service, spreadsheet_id, sheet_name))
    return False


def _write_values(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    values: Sequence[Sequence[Any]],
    calls: list[tuple[Any, str, str, tuple[tuple[Any, ...], ...]]],
) -> None:
    calls.append(
        (service, spreadsheet_id, sheet_name, tuple(tuple(row) for row in values))
    )


class _FakeRequest:
    def __init__(self, response: Mapping[str, Any] | None = None):
        self._response = response or {}

    def execute(self) -> Mapping[str, Any]:
        return self._response


class _FakeSheetsService:
    def __init__(
        self,
        existing_sheet_names: list[str],
        annotation_values: list[list[str]] | None = None,
        tenancy_values: list[list[str]] | None = None,
        manual_entry_values: list[list[Any]] | None = None,
        receipt_association_values: list[list[str]] | None = None,
        squashed_parent_id_values: list[list[str]] | None = None,
    ):
        self._existing_sheet_names = existing_sheet_names
        self._annotation_values = annotation_values or []
        self._tenancy_values = tenancy_values or []
        self._manual_entry_values = manual_entry_values or []
        self._receipt_association_values = receipt_association_values or []
        self._squashed_parent_id_values = squashed_parent_id_values or []
        self.get_requests: list[Mapping[str, Any]] = []
        self.value_get_requests: list[Mapping[str, Any]] = []
        self.batch_update_requests: list[Mapping[str, Any]] = []
        self.clear_requests: list[Mapping[str, Any]] = []
        self.update_requests: list[Mapping[str, Any]] = []

    def spreadsheets(self) -> _FakeSheetsService:
        return self

    def get(self, **kwargs: Any) -> _FakeRequest:
        if "range" in kwargs:
            self.value_get_requests.append(kwargs)
            if kwargs["range"].endswith("!A:D"):
                values = self._tenancy_values
            elif kwargs["range"].endswith("'Manual Entries'!A:I"):
                values = self._manual_entry_values
            elif kwargs["range"].endswith("'Receipt Associations'!A:C"):
                values = self._receipt_association_values
            elif kwargs["range"].endswith("'Squashed'!A:A"):
                values = self._squashed_parent_id_values
            else:
                values = self._annotation_values
            return _FakeRequest({"values": values})
        self.get_requests.append(kwargs)
        return _FakeRequest(
            {
                "sheets": [
                    {"properties": {"title": name}}
                    for name in self._existing_sheet_names
                ]
            }
        )

    def batchUpdate(self, **kwargs: Any) -> _FakeRequest:
        self.batch_update_requests.append(kwargs)
        return _FakeRequest()

    def values(self) -> _FakeSheetsService:
        return self

    def clear(self, **kwargs: Any) -> _FakeRequest:
        self.clear_requests.append(kwargs)
        return _FakeRequest()

    def update(self, **kwargs: Any) -> _FakeRequest:
        self.update_requests.append(kwargs)
        return _FakeRequest()


def _fake_client(token: str, client: Any) -> Any:
    assert token == "test-token"
    return client
