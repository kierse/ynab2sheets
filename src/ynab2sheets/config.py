"""Load local, non-secret ynab2sheets configuration from TOML."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised only on Python 3.10.
    import tomli as tomllib

DEFAULT_CONFIG_PATH = Path.home() / ".ynab2sheets" / "config.toml"


class ConfigError(ValueError):
    """A missing or invalid local ynab2sheets configuration value."""


@dataclass(frozen=True)
class AppConfig:
    """Configuration values that can be shared by multiple commands."""

    credentials_path: Path
    token_path: Path
    spreadsheet_id: str
    ledger_sheet: str
    intake_folder_id: str
    receipt_folder_ids: Mapping[str, str]
    ynab_access_token_path: Path
    ynab_budget_id: str
    ynab_category_group_prefix: str
    ynab_ignore_flag: str
    ynab_squash_split_flag: str
    ynab_ignore_category_group_prefixes: tuple[str, ...] = ()
    ynab_ignore_ready_to_assign_payee_ids: tuple[str, ...] = ()
    ynab_ready_to_assign_category_ids: tuple[str, ...] = ()
    receipt_match_date_window_days: int = 3

    def receipt_folder_id(self, year: int) -> str | None:
        """Return the configured receipt folder ID for a calendar year."""
        return self.receipt_folder_ids.get(str(year))


def _table(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a TOML table.")
    return value


def _optional_string(table: Mapping[str, Any], key: str, section: str) -> str | None:
    value = table.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{section}.{key} must be a non-empty string.")
    return value


def _required_string(table: Mapping[str, Any], key: str, section: str) -> str:
    value = _optional_string(table, key, section)
    if value is None:
        raise ConfigError(f"{section}.{key} is required.")
    return value


def _optional_string_list(
    table: Mapping[str, Any], key: str, section: str
) -> tuple[str, ...]:
    """Return an optional TOML string array, defaulting to an empty tuple."""
    value = table.get(key, [])
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item for item in value
    ):
        raise ConfigError(f"{section}.{key} must be an array of non-empty strings.")
    return tuple(value)


def load_config(path: Path) -> AppConfig:
    """Read a complete TOML configuration file."""
    try:
        with path.open("rb") as file_handle:
            data = tomllib.load(file_handle)
    except FileNotFoundError as error:
        raise ConfigError(
            f"Configuration file not found: {path}. Create it from config.example.toml "
            "or pass --config with another path."
        ) from error
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(
            f"Configuration file is not valid TOML: {path} ({error})"
        ) from error

    google = _table(data, "google")
    ledger = _table(data, "ledger")
    drive = _table(data, "drive")
    receipts = _table(data, "receipts")
    ynab = _table(data, "ynab")
    folder_ids = receipts.get("year_folders", {})
    if not isinstance(folder_ids, dict) or not folder_ids or any(
        not isinstance(year, str) or not isinstance(folder_id, str) or not folder_id
        for year, folder_id in folder_ids.items()
    ):
        raise ConfigError("receipts.year_folders must map year strings to folder IDs.")
    ignore_flag = _required_flag(ynab, "ignore_flag")
    squash_split_flag = _required_flag(ynab, "squash_split_flag")
    if ignore_flag == squash_split_flag:
        raise ConfigError("ynab.ignore_flag and ynab.squash_split_flag must differ.")

    return AppConfig(
        credentials_path=Path(
            _required_string(google, "credentials_path", "google")
        ).expanduser(),
        token_path=Path(_required_string(google, "token_path", "google")).expanduser(),
        spreadsheet_id=_required_string(ledger, "spreadsheet_id", "ledger"),
        ledger_sheet=_required_string(ledger, "sheet", "ledger"),
        intake_folder_id=_required_string(drive, "intake_folder_id", "drive"),
        receipt_folder_ids=folder_ids,
        receipt_match_date_window_days=_optional_nonnegative_int(
            receipts, "match_date_window_days", "receipts", default=3
        ),
        ynab_access_token_path=Path(
            _required_string(ynab, "access_token_path", "ynab")
        ).expanduser(),
        ynab_budget_id=_required_string(ynab, "budget_id", "ynab"),
        ynab_category_group_prefix=_required_string(
            ynab, "category_group_prefix", "ynab"
        ),
        ynab_ignore_flag=ignore_flag,
        ynab_squash_split_flag=squash_split_flag,
        ynab_ignore_category_group_prefixes=_optional_string_list(
            ynab, "ignore_category_group_prefixes", "ynab"
        ),
        ynab_ignore_ready_to_assign_payee_ids=_optional_string_list(
            ynab, "ignore_ready_to_assign_payee_ids", "ynab"
        ),
        ynab_ready_to_assign_category_ids=_optional_string_list(
            ynab, "ready_to_assign_category_ids", "ynab"
        ),
    )


def _required_flag(table: Mapping[str, Any], key: str) -> str:
    value = _required_string(table, key, "ynab")
    valid_flags = {"red", "orange", "yellow", "green", "blue", "purple"}
    if value not in valid_flags:
        allowed_values = ", ".join(sorted(valid_flags))
        raise ConfigError(f"ynab.{key} must be one of: {allowed_values}.")
    return value


def _optional_nonnegative_int(
    table: Mapping[str, Any], key: str, section: str, *, default: int
) -> int:
    """Return an optional non-negative integer configuration value."""
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(f"{section}.{key} must be a non-negative integer.")
    return value
