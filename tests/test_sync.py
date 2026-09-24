from __future__ import annotations

import argparse
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ynab2sheets.config import AppConfig
from ynab2sheets.sync import (
    AUDIT_HEADERS,
    AccountInfo,
    CategoryInfo,
    YnabApiError,
    YnabClient,
    add_arguments,
    audit_sheet_values,
    load_access_token,
    prepare_audit_rows,
    rebuild_audit_sheet,
    run,
)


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

    preparation = prepare_audit_rows(transactions, categories, _accounts(), settings)

    assert len(preparation.audit_rows) == 3
    hydro, split_01, split_02 = preparation.audit_rows
    assert hydro.transaction_date == date(2026, 9, 22)
    assert hydro.unit == "Main"
    assert hydro.type_1 == "Utility"
    assert hydro.type_2 == "Hydro"
    assert hydro.amount == Decimal("-91.43")
    assert hydro.transaction_type == "Credit"
    assert hydro.account_name == "T-BMO MC"
    assert hydro.account_type == "creditCard"
    assert split_01.parent_transaction_id == "split"
    assert split_01.source_id == "split-01"
    assert split_01.unit == "01"
    assert split_01.payee == "Test Payee"
    assert split_01.memo == "Parent memo"
    assert split_01.is_split is True
    assert split_01.squash_split is True
    assert split_02.payee == "Child Payee"
    assert split_02.memo == "Child memo"
    assert preparation.report.skipped_unapproved == 1
    assert preparation.report.skipped_uncleared == 1
    assert preparation.report.skipped_ignored == 1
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
        [_transaction("loss", category_id="losses")], categories, _accounts(), settings
    )

    assert preparation.audit_rows[0].type_1 == "Losses"
    assert preparation.audit_rows[0].type_2 == ""
    assert preparation.report.validation_issues == ()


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
        transactions, categories, _accounts(), _settings()
    )

    chequing_expense, credit_card_income = preparation.audit_rows
    assert chequing_expense.transaction_type == "Debit"
    assert credit_card_income.transaction_type == "Credit"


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


def test_ynab_client_uses_read_only_plan_endpoints() -> None:
    calls: list[tuple[str, Mapping[str, str]]] = []

    def json_get(url: str, headers: Mapping[str, str]) -> Mapping[str, Any]:
        calls.append((url, headers))
        if url.endswith("/categories"):
            return {
                "data": {
                    "category_groups": [
                        {
                            "name": "🏠 10 Irene > Main",
                            "categories": [{"id": "hydro", "name": "Utility > Hydro"}],
                        }
                    ]
                }
            }
        if url.endswith("/accounts"):
            return {
                "data": {
                    "accounts": [
                        {
                            "id": "credit-card-id",
                            "name": "T-BMO MC",
                            "type": "creditCard",
                        }
                    ]
                }
            }
        return {"data": {"transactions": []}}

    client = YnabClient("access-token", json_get)

    assert client.fetch_categories("budget-id")["hydro"].group_name.endswith("Main")
    account = client.fetch_accounts("budget-id")["credit-card-id"]
    assert account.account_name == "T-BMO MC"
    assert account.account_type == "creditCard"
    assert client.fetch_transactions("budget-id") == []
    assert [url for url, _ in calls] == [
        "https://api.ynab.com/v1/plans/budget-id/categories",
        "https://api.ynab.com/v1/plans/budget-id/accounts",
        "https://api.ynab.com/v1/plans/budget-id/transactions",
    ]
    assert all(
        headers["Authorization"] == "Bearer access-token" for _, headers in calls
    )


def test_run_reports_preflight_without_sheet_changes(tmp_path: Path) -> None:
    token_path = tmp_path / "ynab-token.txt"
    token_path.write_text("test-token\n", encoding="utf-8")
    settings = _settings(ynab_access_token_path=token_path)
    messages: list[str] = []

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

    result = run(
        argparse.Namespace(settings=settings),
        writer=messages.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
        google_services_factory=_unexpected_google_services,
    )

    assert result == 0
    assert "Eligible Audit rows: 1" in messages
    assert messages[-1] == (
        "Would rebuild 'Audit' with 1 Audit rows. Add --apply to write it."
    )


def test_run_apply_rebuilds_the_audit_tab(tmp_path: Path) -> None:
    token_path = tmp_path / "ynab-token.txt"
    token_path.write_text("test-token\n", encoding="utf-8")
    settings = _settings(ynab_access_token_path=token_path)
    messages: list[str] = []
    google_calls: list[tuple[Path, Path]] = []
    audit_calls: list[tuple[Any, str, str, tuple[Any, ...]]] = []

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
    )

    assert result == 0
    assert google_calls == [(Path("client.json"), Path("token.json"))]
    assert audit_calls[0][:3] == (sheets_service, "spreadsheet-id", "Audit")
    assert audit_calls[0][3][0].source_id == "transaction"
    assert messages[-1] == "Rebuilt 'Audit' with 1 Audit rows."


def test_audit_sheet_values_preserve_raw_ynab_audit_data() -> None:
    categories = {
        "hydro": CategoryInfo("hydro", "🏠 10 Irene > Main", "Utility > Hydro")
    }
    preparation = prepare_audit_rows(
        [_transaction("transaction", category_id="hydro")],
        categories,
        _accounts(),
        _settings(),
    )

    values = audit_sheet_values(preparation.audit_rows)

    assert values[0] == list(AUDIT_HEADERS)
    assert values[1] == [
        "transaction",
        "transaction",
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

    preparation = prepare_audit_rows(transactions, categories, accounts, _settings())

    assert preparation.audit_rows == ()
    assert preparation.report.validation_issues == (
        "unknown: unknown account ID not-in-accounts",
        "unsupported: unsupported account type 'mortgage'",
    )


def test_load_access_token_rejects_an_empty_file(tmp_path: Path) -> None:
    token_path = tmp_path / "ynab-token.txt"
    token_path.touch()

    with pytest.raises(YnabApiError, match="is empty"):
        load_access_token(token_path)


def _settings(**overrides: Any) -> AppConfig:
    values: dict[str, Any] = {
        "credentials_path": Path("client.json"),
        "token_path": Path("token.json"),
        "spreadsheet_id": "spreadsheet-id",
        "ledger_sheet": "Ledger",
        "intake_folder_id": "intake-folder-id",
        "receipt_folder_ids": {"2026": "receipts-folder-id"},
        "ynab_access_token_path": Path("ynab-token.txt"),
        "ynab_budget_id": "budget-id",
        "ynab_category_group_prefix": "🏠 10 Irene > ",
        "ynab_ignore_flag": "red",
        "ynab_squash_split_flag": "blue",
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
        "payee_name": "Test Payee",
        "category_id": "main-hydro",
        "transfer_account_id": None,
        "deleted": False,
        "subtransactions": [],
    }
    transaction.update(overrides)
    return transaction


def _accounts() -> dict[str, AccountInfo]:
    return {
        "chequing-id": AccountInfo("chequing-id", "Property Chequing", "checking"),
        "credit-card-id": AccountInfo("credit-card-id", "T-BMO MC", "creditCard"),
    }


def _unexpected_google_services(_: Path, __: Path) -> tuple[Any, Any]:
    raise AssertionError("Google services should not be requested for a dry run.")


def _google_services(
    credentials_path: Path,
    token_path: Path,
    calls: list[tuple[Path, Path]],
    sheets_service: Any,
) -> tuple[Any, Any]:
    calls.append((credentials_path, token_path))
    return object(), sheets_service


class _FakeRequest:
    def __init__(self, response: Mapping[str, Any] | None = None):
        self._response = response or {}

    def execute(self) -> Mapping[str, Any]:
        return self._response


class _FakeSheetsService:
    def __init__(self, existing_sheet_names: list[str]):
        self._existing_sheet_names = existing_sheet_names
        self.get_requests: list[Mapping[str, Any]] = []
        self.batch_update_requests: list[Mapping[str, Any]] = []
        self.clear_requests: list[Mapping[str, Any]] = []
        self.update_requests: list[Mapping[str, Any]] = []

    def spreadsheets(self) -> _FakeSheetsService:
        return self

    def get(self, **kwargs: Any) -> _FakeRequest:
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
