"""Load local, non-secret ynab2sheets configuration from TOML."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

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
    folder_ids = receipts.get("year_folders", {})
    if not isinstance(folder_ids, dict) or not folder_ids or any(
        not isinstance(year, str) or not isinstance(folder_id, str) or not folder_id
        for year, folder_id in folder_ids.items()
    ):
        raise ConfigError("receipts.year_folders must map year strings to folder IDs.")

    return AppConfig(
        credentials_path=Path(
            _required_string(google, "credentials_path", "google")
        ).expanduser(),
        token_path=Path(_required_string(google, "token_path", "google")).expanduser(),
        spreadsheet_id=_required_string(ledger, "spreadsheet_id", "ledger"),
        ledger_sheet=_required_string(ledger, "sheet", "ledger"),
        intake_folder_id=_required_string(drive, "intake_folder_id", "drive"),
        receipt_folder_ids=folder_ids,
    )

