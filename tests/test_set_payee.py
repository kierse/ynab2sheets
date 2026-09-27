from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from ynab2sheets.config import AppConfig
from ynab2sheets.set_payee import add_arguments, run
from ynab2sheets.ynab import YnabApiError


def test_add_arguments_accepts_apply_payee_and_source_ids() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        ["--apply", "canonical-payee-id", "transaction-1", "transaction-2"]
    )

    assert args.apply is True
    assert args.payee_id == "canonical-payee-id"
    assert args.source_ids == ["transaction-1", "transaction-2"]


def test_run_previews_validated_payee_updates_without_writing(tmp_path: Path) -> None:
    messages: list[str] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            assert budget_id == "budget-id"
            return [_payee("canonical-payee-id", "Canonical Payee")]

        def fetch_transactions(self, budget_id: str) -> list[dict[str, Any]]:
            assert budget_id == "budget-id"
            return [
                _transaction("transaction-1", "Old Payee"),
                _transaction("transaction-2", "Another Old Payee"),
            ]

        def update_transactions_payee(
            self, budget_id: str, payee_id: str, transaction_ids: tuple[str, ...]
        ) -> tuple[str, ...]:
            pytest.fail("Preview must not update YNAB.")

    result = run(
        _args(_settings(tmp_path)),
        writer=messages.append,
        error_writer=lambda message: pytest.fail(message),
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 0
    assert messages == [
        "WOULD SET PAYEE transaction-1: 'Old Payee' -> 'Canonical Payee'",
        "WOULD SET PAYEE transaction-2: 'Another Old Payee' -> 'Canonical Payee'",
        "Preview only. Add --apply to update 2 transaction(s) in YNAB.",
    ]


def test_run_applies_only_transactions_that_need_a_payee_change(tmp_path: Path) -> None:
    messages: list[str] = []
    update_calls: list[tuple[str, str, tuple[str, ...]]] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            return [_payee("canonical-payee-id", "Canonical Payee")]

        def fetch_transactions(self, budget_id: str) -> list[dict[str, Any]]:
            return [
                _transaction("already-set", "Canonical Payee", "canonical-payee-id"),
                _transaction("needs-change", "Old Payee"),
            ]

        def update_transactions_payee(
            self, budget_id: str, payee_id: str, transaction_ids: tuple[str, ...]
        ) -> tuple[str, ...]:
            update_calls.append((budget_id, payee_id, transaction_ids))
            return transaction_ids

    result = run(
        _args(_settings(tmp_path), apply=True, source_ids=["already-set", "needs-change"]),
        writer=messages.append,
        error_writer=lambda message: pytest.fail(message),
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 0
    assert update_calls == [
        ("budget-id", "canonical-payee-id", ("needs-change",)),
    ]
    assert messages == [
        "UPDATED PAYEE needs-change: 'Old Payee' -> 'Canonical Payee'",
        "Updated payee on 1 transaction(s) in YNAB.",
    ]


def test_run_previews_split_parent_update_from_a_child_source_id(tmp_path: Path) -> None:
    messages: list[str] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            return [_payee("canonical-payee-id", "Canonical Payee")]

        def fetch_transactions(self, budget_id: str) -> list[dict[str, Any]]:
            return [
                {
                    **_transaction("parent", "Old Payee"),
                    "subtransactions": [{"id": "child"}],
                }
            ]

        def update_transactions_payee(
            self, budget_id: str, payee_id: str, transaction_ids: tuple[str, ...]
        ) -> tuple[str, ...]:
            pytest.fail("Preview must not update YNAB.")

    result = run(
        _args(_settings(tmp_path), source_ids=["child"]),
        writer=messages.append,
        error_writer=lambda message: pytest.fail(message),
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 0
    assert messages == [
        (
            "WOULD SET PARENT PAYEE parent (split; child payees unchanged; "
            "selected via split row child): 'Old Payee' -> 'Canonical Payee'"
        ),
        "Preview only. Add --apply to update 1 transaction(s) in YNAB.",
    ]


def test_run_rejects_a_split_parent_id_instead_of_an_audit_source_id(
    tmp_path: Path,
) -> None:
    errors: list[str] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            return [_payee("canonical-payee-id", "Canonical Payee")]

        def fetch_transactions(self, budget_id: str) -> list[dict[str, Any]]:
            return [
                {
                    **_transaction("parent", "Old Payee"),
                    "subtransactions": [{"id": "child"}],
                }
            ]

        def update_transactions_payee(
            self, budget_id: str, payee_id: str, transaction_ids: tuple[str, ...]
        ) -> tuple[str, ...]:
            pytest.fail("Invalid source input must prevent updates.")

    result = run(
        _args(_settings(tmp_path), apply=True, source_ids=["parent"]),
        writer=lambda message: pytest.fail(message),
        error_writer=errors.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 1
    assert errors == [
        "parent: identifies a split parent; use one of its Audit Source IDs instead."
    ]


def test_run_updates_a_split_parent_once_when_given_multiple_source_ids(
    tmp_path: Path,
) -> None:
    update_calls: list[tuple[str, str, tuple[str, ...]]] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            return [_payee("canonical-payee-id", "Canonical Payee")]

        def fetch_transactions(self, budget_id: str) -> list[dict[str, Any]]:
            return [
                {
                    **_transaction("parent", "Old Payee"),
                    "subtransactions": [{"id": "child-1"}, {"id": "child-2"}],
                }
            ]

        def update_transactions_payee(
            self, budget_id: str, payee_id: str, transaction_ids: tuple[str, ...]
        ) -> tuple[str, ...]:
            update_calls.append((budget_id, payee_id, transaction_ids))
            return transaction_ids

    result = run(
        _args(
            _settings(tmp_path),
            apply=True,
            source_ids=["child-1", "child-2"],
        ),
        writer=lambda message: None,
        error_writer=lambda message: pytest.fail(message),
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 0
    assert update_calls == [("budget-id", "canonical-payee-id", ("parent",))]


def test_run_rejects_an_unknown_target_payee_before_updating(tmp_path: Path) -> None:
    errors: list[str] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            return []

        def fetch_transactions(self, budget_id: str) -> list[dict[str, Any]]:
            pytest.fail("A target payee must be validated first.")

        def update_transactions_payee(
            self, budget_id: str, payee_id: str, transaction_ids: tuple[str, ...]
        ) -> tuple[str, ...]:
            pytest.fail("An unknown target payee must prevent updates.")

    result = run(
        _args(_settings(tmp_path), apply=True, source_ids=["transaction-1"]),
        writer=lambda message: pytest.fail(message),
        error_writer=errors.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 1
    assert errors == [
        "No active non-transfer payee with ID 'canonical-payee-id' exists."
    ]


def test_run_reports_ynab_update_errors_without_claiming_success(tmp_path: Path) -> None:
    messages: list[str] = []
    errors: list[str] = []

    class FakeClient:
        def fetch_payees(self, budget_id: str) -> list[dict[str, Any]]:
            return [_payee("canonical-payee-id", "Canonical Payee")]

        def fetch_transactions(self, budget_id: str) -> list[dict[str, Any]]:
            return [_transaction("transaction-1", "Old Payee")]

        def update_transactions_payee(
            self, budget_id: str, payee_id: str, transaction_ids: tuple[str, ...]
        ) -> tuple[str, ...]:
            raise YnabApiError("YNAB API returned HTTP 403.")

    result = run(
        _args(_settings(tmp_path), apply=True, source_ids=["transaction-1"]),
        writer=messages.append,
        error_writer=errors.append,
        client_factory=lambda token: _fake_client(token, FakeClient()),
    )

    assert result == 1
    assert messages == []
    assert errors == ["YNAB API returned HTTP 403."]


def _args(
    settings: AppConfig,
    *,
    apply: bool = False,
    source_ids: list[str] | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        apply=apply,
        payee_id="canonical-payee-id",
        source_ids=source_ids or ["transaction-1", "transaction-2"],
        settings=settings,
    )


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


def _payee(payee_id: str, name: str) -> dict[str, Any]:
    return {
        "id": payee_id,
        "name": name,
        "deleted": False,
        "transfer_account_id": None,
    }


def _transaction(
    transaction_id: str, payee_name: str, payee_id: str = "old-payee-id"
) -> dict[str, Any]:
    return {
        "id": transaction_id,
        "payee_id": payee_id,
        "payee_name": payee_name,
        "deleted": False,
        "transfer_account_id": None,
        "subtransactions": [],
    }


def _fake_client(token: str, client: Any) -> Any:
    assert token == "test-token"
    return client
