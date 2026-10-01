from pathlib import Path

import pytest

from ynab2sheets.config import ConfigError, load_config


def test_load_config_reads_shared_command_settings(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[google]
credentials_path = "/secure/client.json"
token_path = "/secure/token.json"

[ledger]
spreadsheet_id = "spreadsheet-id"
sheet = "Ledger"

[drive]
intake_folder_id = "intake-folder-id"

[receipts.year_folders]
"2026" = "receipts-folder-id"

[ynab]
access_token_path = "/secure/ynab-token.txt"
budget_id = "budget-id"
category_group_prefix = "🏠 10 Irene > "
squash_split_flag = "blue"
""".strip(),
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.credentials_path == Path("/secure/client.json")
    assert config.token_path == Path("/secure/token.json")
    assert config.spreadsheet_id == "spreadsheet-id"
    assert config.ledger_sheet == "Ledger"
    assert config.intake_folder_id == "intake-folder-id"
    assert config.receipt_folder_id(2026) == "receipts-folder-id"
    assert config.ynab_access_token_path == Path("/secure/ynab-token.txt")
    assert config.ynab_budget_id == "budget-id"
    assert config.ynab_ignore_category_group_prefixes == ()
    assert config.ynab_ignore_ready_to_assign_payee_ids == ()
    assert config.ynab_ready_to_assign_category_ids == ()
    assert config.receipt_match_date_window_days == 3


def test_load_config_reads_ynab_configured_exclusions(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[google]
credentials_path = "client.json"
token_path = "token.json"

[ledger]
spreadsheet_id = "spreadsheet-id"
sheet = "Ledger"

[drive]
intake_folder_id = "intake-folder-id"

[receipts]
match_date_window_days = 7

[receipts.year_folders]
"2026" = "receipts-folder-id"

[ynab]
access_token_path = "ynab-token.txt"
budget_id = "budget-id"
category_group_prefix = "🏠 10 Irene > "
squash_split_flag = "blue"
ignore_category_group_prefixes = ["🏠 Other Property > "]
ignore_ready_to_assign_payee_ids = ["other-property-payee-id"]
ready_to_assign_category_ids = ["contingency-category-id"]
""".strip(),
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.ynab_ignore_category_group_prefixes == ("🏠 Other Property > ",)
    assert config.ynab_ignore_ready_to_assign_payee_ids == (
        "other-property-payee-id",
    )
    assert config.ynab_ready_to_assign_category_ids == (
        "contingency-category-id",
    )
    assert config.receipt_match_date_window_days == 7


def test_load_config_explains_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Create it from config.example.toml"):
        load_config(tmp_path / "missing.toml")


def test_load_config_requires_every_shared_setting(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[google]
credentials_path = "client.json"

[ledger]
spreadsheet_id = "spreadsheet-id"
sheet = "Ledger"

[drive]
intake_folder_id = "intake-folder-id"

[receipts.year_folders]
"2026" = "receipts-folder-id"

[ynab]
access_token_path = "ynab-token.txt"
budget_id = "budget-id"
category_group_prefix = "🏠 10 Irene > "
squash_split_flag = "blue"
""".strip(),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="google.token_path is required"):
        load_config(config_path)


def test_load_config_rejects_the_retired_ynab_ignore_flag(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[google]
credentials_path = "client.json"
token_path = "token.json"

[ledger]
spreadsheet_id = "spreadsheet-id"
sheet = "Ledger"

[drive]
intake_folder_id = "intake-folder-id"

[receipts.year_folders]
"2026" = "receipts-folder-id"

[ynab]
access_token_path = "ynab-token.txt"
budget_id = "budget-id"
category_group_prefix = "🏠 10 Irene > "
ignore_flag = "red"
squash_split_flag = "blue"
""".strip(),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="ynab.ignore_flag is no longer supported"):
        load_config(config_path)
