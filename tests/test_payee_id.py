from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from ynab2sheets.config import AppConfig
from ynab2sheets.payee_id import (
    PayeeIdError,
    add_arguments,
    resolve_payee_id,
    run,
)
from ynab2sheets.ynab import YnabApiError


def test_add_arguments_accepts_name_and_create_flag() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(["--create", "Home Depot"])

    assert args.name == "Home Depot"
    assert args.create is True


def test_run_prints_existing_payee_id_without_creating(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    messages: list[str] = []
    errors: list[str] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            assert budget_id == "budget-id"
            return [_payee("home-depot-id", "Home Depot")]

        def create_payee(self, budget_id: str, name: str) -> dict[str, Any]:
            pytest.fail("An existing payee must not be created.")

    result = run(
        argparse.Namespace(name="Home Depot", create=False, settings=settings),
        writer=messages.append,
        error_writer=errors.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 0
    assert messages == ["home-depot-id"]
    assert errors == []


def test_run_fails_for_missing_payee_without_create_flag(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    messages: list[str] = []
    errors: list[str] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            return []

        def create_payee(self, budget_id: str, name: str) -> dict[str, Any]:
            pytest.fail("--create was not supplied.")

    result = run(
        argparse.Namespace(name="Home Depot", create=False, settings=settings),
        writer=messages.append,
        error_writer=errors.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 1
    assert messages == []
    assert errors == [
        (
            "No active non-transfer payee named 'Home Depot' exists. "
            "Rerun with --create to create it."
        )
    ]


def test_run_creates_missing_payee_when_create_flag_is_set(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    messages: list[str] = []
    created: list[tuple[str, str]] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            assert budget_id == "budget-id"
            return []

        def create_payee(self, budget_id: str, name: str) -> dict[str, Any]:
            created.append((budget_id, name))
            return _payee("new-payee-id", name)

    result = run(
        argparse.Namespace(name="New Vendor", create=True, settings=settings),
        writer=messages.append,
        error_writer=lambda message: pytest.fail(message),
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 0
    assert created == [("budget-id", "New Vendor")]
    assert messages == ["new-payee-id"]


def test_run_reports_ynab_api_errors_to_stderr(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    errors: list[str] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            raise YnabApiError("YNAB API returned HTTP 401.")

    result = run(
        argparse.Namespace(name="Home Depot", create=False, settings=settings),
        writer=lambda message: pytest.fail(message),
        error_writer=errors.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 1
    assert errors == ["YNAB API returned HTTP 401."]


def test_resolve_payee_id_ignores_deleted_and_transfer_payees() -> None:
    payees = [
        _payee("deleted-id", "Home Depot", deleted=True),
        _payee("transfer-id", "Home Depot", transfer_account_id="account-id"),
    ]

    assert resolve_payee_id(payees, "Home Depot") is None


def test_resolve_payee_id_rejects_duplicate_active_payees() -> None:
    payees = [_payee("first-id", "Home Depot"), _payee("second-id", "Home Depot")]

    with pytest.raises(PayeeIdError, match="multiple active non-transfer payees"):
        resolve_payee_id(payees, "Home Depot")


def _settings(tmp_path: Path) -> AppConfig:
    token_path = tmp_path / "ynab-token.txt"
    token_path.write_text("test-token\n", encoding="utf-8")
    return AppConfig(
        credentials_path=Path("client.json"),
        token_path=Path("google-token.json"),
        spreadsheet_id="spreadsheet-id",
        ledger_sheet="Ledger",
        intake_folder_id="intake-folder-id",
        receipt_folder_ids={"2026": "receipts-folder-id"},
        ynab_access_token_path=token_path,
        ynab_budget_id="budget-id",
        ynab_category_group_prefix="🏠 10 Irene > ",
        ynab_ignore_flag="red",
        ynab_squash_split_flag="blue",
    )


def _payee(
    payee_id: str,
    name: str,
    *,
    deleted: bool = False,
    transfer_account_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": payee_id,
        "name": name,
        "deleted": deleted,
        "transfer_account_id": transfer_account_id,
    }


def _fake_client(token: str, client: Any) -> Any:
    assert token == "test-token"
    return client
