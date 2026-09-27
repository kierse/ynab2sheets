from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from ynab2sheets.ynab import YnabApiError, YnabClient, load_access_token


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
        if url.endswith("/plans/budget-id"):
            return {"data": {"plan": {"first_month": "2024-01-01"}}}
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
        "https://api.ynab.com/v1/plans/budget-id",
        "https://api.ynab.com/v1/plans/budget-id/transactions?since_date=2024-01-01",
    ]
    assert all(
        headers["Authorization"] == "Bearer access-token" for _, headers in calls
    )


def test_ynab_client_fetches_and_creates_payees() -> None:
    get_calls: list[tuple[str, Mapping[str, str]]] = []
    post_calls: list[tuple[str, Mapping[str, str], Mapping[str, Any]]] = []

    def json_get(url: str, headers: Mapping[str, str]) -> Mapping[str, Any]:
        get_calls.append((url, headers))
        return {
            "data": {
                "payees": [
                    {
                        "id": "existing-id",
                        "name": "Home Depot",
                        "deleted": False,
                        "transfer_account_id": None,
                    }
                ]
            }
        }

    def json_post(
        url: str, headers: Mapping[str, str], body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        post_calls.append((url, headers, body))
        return {
            "data": {
                "payee": {
                    "id": "created-id",
                    "name": "New Vendor",
                    "deleted": False,
                    "transfer_account_id": None,
                }
            }
        }

    client = YnabClient("access-token", json_get, json_post)

    assert client.fetch_payees("budget-id")[0]["id"] == "existing-id"
    assert client.create_payee("budget-id", "New Vendor")["id"] == "created-id"
    assert get_calls == [
        (
            "https://api.ynab.com/v1/plans/budget-id/payees",
            {"Authorization": "Bearer access-token"},
        )
    ]
    assert post_calls == [
        (
            "https://api.ynab.com/v1/plans/budget-id/payees",
            {"Authorization": "Bearer access-token"},
            {"payee": {"name": "New Vendor"}},
        )
    ]


def test_ynab_client_updates_multiple_transaction_payees() -> None:
    patch_calls: list[tuple[str, Mapping[str, str], Mapping[str, Any]]] = []

    def json_patch(
        url: str, headers: Mapping[str, str], body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        patch_calls.append((url, headers, body))
        return {"data": {"transaction_ids": ["transaction-1", "transaction-2"]}}

    client = YnabClient("access-token", json_patch=json_patch)

    assert client.update_transactions_payee(
        "budget-id", "payee-id", ("transaction-1", "transaction-2")
    ) == ("transaction-1", "transaction-2")
    assert patch_calls == [
        (
            "https://api.ynab.com/v1/plans/budget-id/transactions",
            {"Authorization": "Bearer access-token"},
            {
                "transactions": [
                    {"id": "transaction-1", "payee_id": "payee-id"},
                    {"id": "transaction-2", "payee_id": "payee-id"},
                ]
            },
        )
    ]


def test_load_access_token_rejects_an_empty_file(tmp_path: Path) -> None:
    token_path = tmp_path / "ynab-token.txt"
    token_path.touch()

    with pytest.raises(YnabApiError, match="is empty"):
        load_access_token(token_path)
