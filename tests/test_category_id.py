from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from ynab2sheets.category_id import (
    CategoryIdError,
    add_arguments,
    resolve_category_id,
    run,
)
from ynab2sheets.config import AppConfig
from ynab2sheets.ynab import CategoryInfo, YnabApiError


def test_add_arguments_accepts_name_and_optional_group() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(["--group", "Income", "Contingency"])

    assert args.group == "Income"
    assert args.name == "Contingency"


def test_run_prints_matching_category_id(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    messages: list[str] = []

    class FakeClient:
        def fetch_categories(self, budget_id: str) -> dict[str, CategoryInfo]:
            assert budget_id == "budget-id"
            return {"contingency-id": _category("contingency-id", "Contingency")}

    result = run(
        argparse.Namespace(name="Contingency", group=None, settings=settings),
        writer=messages.append,
        error_writer=lambda message: pytest.fail(message),
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 0
    assert messages == ["contingency-id"]


def test_run_reports_missing_category_to_stderr(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    errors: list[str] = []

    class FakeClient:
        def fetch_categories(self, budget_id: str) -> dict[str, CategoryInfo]:
            return {}

    result = run(
        argparse.Namespace(name="Contingency", group=None, settings=settings),
        writer=lambda message: pytest.fail(message),
        error_writer=errors.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 1
    assert errors == ["No YNAB category named 'Contingency' exists."]


def test_resolve_category_id_requires_group_for_ambiguous_name() -> None:
    categories = {
        "first-id": _category("first-id", "Contingency", "Income"),
        "second-id": _category("second-id", "Contingency", "Savings"),
    }

    with pytest.raises(CategoryIdError, match="Rerun with --group"):
        resolve_category_id(categories, "Contingency")

    assert resolve_category_id(categories, "Contingency", "Savings") == "second-id"


def test_run_reports_ynab_api_errors_to_stderr(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    errors: list[str] = []

    class FakeClient:
        def fetch_categories(self, budget_id: str) -> dict[str, CategoryInfo]:
            raise YnabApiError("YNAB API returned HTTP 401.")

    result = run(
        argparse.Namespace(name="Contingency", group=None, settings=settings),
        writer=lambda message: pytest.fail(message),
        error_writer=errors.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 1
    assert errors == ["YNAB API returned HTTP 401."]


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


def _category(
    category_id: str, name: str, group_name: str = "Ready to assign"
) -> CategoryInfo:
    return CategoryInfo(category_id, group_name, name)


def _fake_client(token: str, client: Any) -> Any:
    assert token == "test-token"
    return client
