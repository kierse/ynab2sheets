import argparse
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest

from ynab2sheets.config import AppConfig
from ynab2sheets.sync import (
    AccountInfo,
    CategoryInfo,
    YnabApiError,
    YnabClient,
    load_access_token,
    prepare_audit_rows,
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
    )

    assert result == 0
    assert "Eligible Audit rows: 1" in messages
    assert messages[-1] == "No Google Sheet data was changed."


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


def _fake_client(token: str, client: Any) -> Any:
    assert token == "test-token"
    return client
