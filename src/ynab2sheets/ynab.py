"""Minimal YNAB API client shared by ynab2sheets commands."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API_BASE_URL = "https://api.ynab.com/v1"
JsonResponse = Mapping[str, Any]
JsonGetter = Callable[[str, Mapping[str, str]], JsonResponse]
JsonPoster = Callable[[str, Mapping[str, str], JsonResponse], JsonResponse]


class YnabApiError(RuntimeError):
    """A response or connectivity problem while using the YNAB API."""


@dataclass(frozen=True)
class CategoryInfo:
    """YNAB category metadata used to classify a transaction."""

    category_id: str
    group_name: str
    category_name: str


@dataclass(frozen=True)
class AccountInfo:
    """YNAB account metadata used to classify a transaction."""

    account_id: str
    account_name: str
    account_type: str


def load_access_token(path: Path) -> str:
    """Read a non-empty YNAB personal access token from a local file."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as error:
        raise YnabApiError(f"YNAB access token file not found: {path}") from error
    if not token:
        raise YnabApiError(f"YNAB access token file is empty: {path}")
    return token


def _read_json_response(request: Request) -> JsonResponse:
    """Execute a YNAB request and return its JSON response."""
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except HTTPError as error:
        raise YnabApiError(f"YNAB API returned HTTP {error.code}.") from error
    except URLError as error:
        raise YnabApiError(f"Could not reach the YNAB API: {error.reason}") from error
    except json.JSONDecodeError as error:
        raise YnabApiError("YNAB API returned invalid JSON.") from error
    if not isinstance(payload, dict):
        raise YnabApiError("YNAB API returned an unexpected response.")
    return payload


def _default_json_get(url: str, headers: Mapping[str, str]) -> JsonResponse:
    return _read_json_response(Request(url, headers=dict(headers), method="GET"))


def _default_json_post(
    url: str, headers: Mapping[str, str], body: JsonResponse
) -> JsonResponse:
    request_headers = {**headers, "Content-Type": "application/json"}
    request = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=request_headers,
        method="POST",
    )
    return _read_json_response(request)


class YnabClient:
    """Small YNAB v1 client for the operations used by this application."""

    def __init__(
        self,
        access_token: str,
        json_get: JsonGetter = _default_json_get,
        json_post: JsonPoster = _default_json_post,
    ):
        self._headers = {"Authorization": f"Bearer {access_token}"}
        self._json_get = json_get
        self._json_post = json_post

    def fetch_categories(self, plan_id: str) -> dict[str, CategoryInfo]:
        """Return every category keyed by ID, including archived categories."""
        data = self._get_data(f"plans/{plan_id}/categories")
        groups = _mapping_list(data, "category_groups", "categories response")
        categories: dict[str, CategoryInfo] = {}
        for group in groups:
            group_name = required_text(group, "name", "category group")
            for category in _mapping_list(group, "categories", "category group"):
                category_id = required_text(category, "id", "category")
                categories[category_id] = CategoryInfo(
                    category_id=category_id,
                    group_name=group_name,
                    category_name=required_text(category, "name", "category"),
                )
        return categories

    def fetch_accounts(self, plan_id: str) -> dict[str, AccountInfo]:
        """Return every account keyed by ID."""
        data = self._get_data(f"plans/{plan_id}/accounts")
        accounts: dict[str, AccountInfo] = {}
        for account in _mapping_list(data, "accounts", "accounts response"):
            account_id = required_text(account, "id", "account")
            accounts[account_id] = AccountInfo(
                account_id=account_id,
                account_name=required_text(account, "name", "account"),
                account_type=required_text(account, "type", "account"),
            )
        return accounts

    def fetch_transactions(self, plan_id: str) -> list[Mapping[str, Any]]:
        """Return all non-pending transactions for the configured YNAB plan."""
        data = self._get_data(f"plans/{plan_id}/transactions")
        return _mapping_list(data, "transactions", "transactions response")

    def fetch_payees(self, plan_id: str) -> list[Mapping[str, Any]]:
        """Return all payees for the configured YNAB plan."""
        data = self._get_data(f"plans/{plan_id}/payees")
        return _mapping_list(data, "payees", "payees response")

    def create_payee(self, plan_id: str, name: str) -> Mapping[str, Any]:
        """Create a payee and return YNAB's resulting payee object."""
        data = self._post_data(f"plans/{plan_id}/payees", {"payee": {"name": name}})
        payee = data.get("payee")
        if not isinstance(payee, dict):
            raise YnabApiError("YNAB payee creation did not return a payee object.")
        return payee

    def _get_data(self, path: str) -> Mapping[str, Any]:
        payload = self._json_get(f"{API_BASE_URL}/{path}", self._headers)
        return _response_data(payload)

    def _post_data(self, path: str, body: JsonResponse) -> Mapping[str, Any]:
        payload = self._json_post(f"{API_BASE_URL}/{path}", self._headers, body)
        return _response_data(payload)


def required_text(value: Mapping[str, Any], key: str, context: str) -> str:
    """Return a required non-empty YNAB text field."""
    text = value.get(key)
    if not isinstance(text, str) or not text:
        raise YnabApiError(f"YNAB {context} did not contain a valid {key}.")
    return text


def _response_data(payload: JsonResponse) -> Mapping[str, Any]:
    """Return and validate the standard YNAB API response data object."""
    data = payload.get("data")
    if not isinstance(data, dict):
        raise YnabApiError("YNAB API response did not contain a data object.")
    return data


def _mapping_list(
    value: Mapping[str, Any], key: str, context: str
) -> list[Mapping[str, Any]]:
    items = value.get(key)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise YnabApiError(f"YNAB {context} did not contain a valid {key} list.")
    return items
