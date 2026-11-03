import argparse
from datetime import date
from pathlib import Path

import pytest

from ynab2sheets.rename_receipts import (
    GOOGLE_SCOPES,
    LedgerColumns,
    LedgerRow,
    RenamePlan,
    RenameUpdate,
    add_arguments,
    apply_rename_batches,
    create_rename_plans,
    description_from_existing_filename,
    execute_with_retry,
    get_google_services,
    ledger_rows_for_year,
    list_files_in_folder_tree,
    load_saved_google_credentials,
    make_receipt_prefix,
    make_renamed_filename,
    parse_drive_file_id,
    parse_ledger_date,
    read_google_sheet,
    refresh_google_credentials,
    rename_receipts,
)


def test_add_arguments_parses_all_options() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        [
            "--file",
            "ledger.xlsx",
            "--year",
            "2025",
            "--sheet-name",
            "2025 Ledger",
            "--date-column",
            "b",
            "--payee-column",
            "D",
            "--amount-column",
            "f",
            "--receipt-link-column",
            "G",
            "--apply",
        ]
    )

    assert args.file.name == "ledger.xlsx"
    assert args.year == 2025
    assert args.sheet_name == "2025 Ledger"
    assert args.date_column == "B"
    assert args.payee_column == "D"
    assert args.amount_column == "F"
    assert args.receipt_link_column == "G"
    assert args.apply is True


def test_add_arguments_defaults_apply_to_false() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        [
            "--year",
            "2026",
            "--sheet-name",
            "Accountant View",
        ]
    )

    assert args.file is None
    assert args.sheet_name == "Accountant View"
    assert args.date_column == "A"
    assert args.payee_column == "C"
    assert args.amount_column == "H"
    assert args.receipt_link_column == "K"
    assert args.apply is False


@pytest.mark.parametrize(
    "missing_option",
    ["--year", "--sheet-name"],
)
def test_add_arguments_requires_every_required_option(missing_option: str) -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)
    options = {
        "--file": "ledger.xlsx",
        "--year": "2026",
        "--sheet-name": "Accountant View",
    }
    arguments = [
        item
        for option, value in options.items()
        if option != missing_option
        for item in (option, value)
    ]

    with pytest.raises(SystemExit):
        parser.parse_args(arguments)


def test_add_arguments_allows_a_configured_ledger_source() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        ["--year", "2026", "--sheet-name", "Accountant View"]
    )

    assert args.file is None
    assert args.sheet_name == "Accountant View"
    assert not hasattr(args, "spreadsheet_id")


def test_add_arguments_rejects_removed_spreadsheet_override() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "--spreadsheet-id",
                "spreadsheet-id",
                "--year",
                "2026",
                "--sheet-name",
                "Accountant View",
            ]
        )


def test_add_arguments_rejects_invalid_column_name() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    with pytest.raises(SystemExit):
        parser.parse_args(["--year", "2026", "--amount-column", "G2"])


def test_ledger_rows_for_year_uses_configured_columns() -> None:
    rows = [
        {"_row_number": "1", "B": "date"},
        {"_row_number": "2", "B": "header"},
        {
            "_row_number": "3",
            "B": "46023",
            "D": "Toronto Hydro",
            "F": "93.48",
            "G": "https://drive.google.com/file/d/file-id/view",
        },
    ]

    ledger_rows = ledger_rows_for_year(
        rows,
        2026,
        LedgerColumns(date="B", payee="D", amount="F", receipt_link="G"),
    )

    assert ledger_rows == [
        LedgerRow(3, date(2026, 1, 1), "Toronto Hydro", 93.48, "", "file-id")
    ]


@pytest.mark.parametrize("value", ["46023", "2026-01-01", "2026/01/01"])
def test_parse_ledger_date_accepts_supported_formats(value: str) -> None:
    assert parse_ledger_date(value) == date(2026, 1, 1)


def test_parse_ledger_date_rejects_unsupported_text() -> None:
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        parse_ledger_date("01/01/2026")


def test_parse_drive_file_id() -> None:
    assert (
        parse_drive_file_id("https://drive.google.com/file/d/abc_123-XYZ/view")
        == "abc_123-XYZ"
    )
    assert parse_drive_file_id("https://example.test/no-file") is None


def test_get_google_services_explains_an_invalid_token_file(tmp_path: Path) -> None:
    token_path = tmp_path / "token.json"
    token_path.write_text("not json", encoding="utf-8")

    with pytest.raises(RuntimeError, match="not valid JSON"):
        get_google_services(tmp_path / "client.json", token_path)


def test_load_saved_google_credentials_rejects_a_scope_upgrade(tmp_path: Path) -> None:
    token_path = tmp_path / "token.json"
    token_path.touch()
    credentials = _FakeCredentials(scopes={"https://www.googleapis.com/auth/drive"})
    loaded_paths: list[Path] = []

    result = load_saved_google_credentials(
        token_path,
        lambda path: _load_credentials(path, loaded_paths, credentials),
        GOOGLE_SCOPES,
    )

    assert result is None
    assert loaded_paths == [token_path]


def test_refresh_google_credentials_reauthorizes_after_a_refresh_error() -> None:
    credentials = _FakeCredentials(
        scopes=set(GOOGLE_SCOPES), expired=True, refresh_token="refresh-token"
    )
    request = object()

    result = refresh_google_credentials(credentials, request, _FakeRefreshError)

    assert result is None
    assert credentials.refresh_requests == [request]


def test_execute_with_retry_retries_a_timeout() -> None:
    attempts = 0
    delays: list[float] = []

    def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise TimeoutError("temporary network problem")
        return "completed"

    result = execute_with_retry(
        operation,
        "test request",
        sleep=delays.append,
        jitter=lambda: 0,
    )

    assert result == "completed"
    assert attempts == 3
    assert delays == [1, 2]


def test_list_files_in_folder_tree_recursively_reads_file_metadata() -> None:
    class FakeRequest:
        def __init__(self, response: dict[str, object]) -> None:
            self.response = response

        def execute(self) -> dict[str, object]:
            return self.response

    class FakeFiles:
        def __init__(self) -> None:
            self.queries: list[str] = []

        def list(self, **arguments: object) -> FakeRequest:
            query = str(arguments["q"])
            self.queries.append(query)
            if "'year-folder'" in query:
                return FakeRequest(
                    {
                        "files": [
                            {"id": "receipt-a", "name": "a.pdf", "mimeType": "pdf"},
                            {
                                "id": "month-folder",
                                "name": "September",
                                "mimeType": "application/vnd.google-apps.folder",
                            },
                        ]
                    }
                )
            return FakeRequest(
                {"files": [{"id": "receipt-b", "name": "b.jpg", "mimeType": "jpg"}]}
            )

    class FakeService:
        def __init__(self) -> None:
            self.file_resource = FakeFiles()

        def files(self) -> FakeFiles:
            return self.file_resource

    service = FakeService()

    files = list_files_in_folder_tree(service, "year-folder")

    assert files == {"receipt-a": "a.pdf", "receipt-b": "b.jpg"}
    assert len(service.file_resource.queries) == 2


def test_rename_receipts_uses_folder_metadata_without_file_get_requests() -> None:
    class FakeService:
        def files(self) -> None:
            raise AssertionError("Folder metadata should avoid a files.get request.")

    plans = [
        RenamePlan("inside", (3,), "2026-01-01 - Hydro - 10.00", -10),
        RenamePlan("outside", (4,), "2026-01-02 - Hydro - 20.00", -20),
    ]

    result = rename_receipts(
        FakeService(),
        plans,
        apply=False,
        existing_filenames={"inside": "2026-01-01 unit 01 hydro.pdf"},
    )

    assert result.changed == 1
    assert result.failed == 1


def test_apply_rename_batches_groups_updates_in_sets_of_one_hundred() -> None:
    class FakeUpdateRequest:
        def __init__(self, file_id: str) -> None:
            self.file_id = file_id

    class FakeFiles:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def update(
            self,
            *,
            fileId: str,
            body: dict[str, str],
            fields: str,
            addParents: str | None = None,
            removeParents: str | None = None,
        ) -> FakeUpdateRequest:
            assert body["name"]
            assert fields == "id,name"
            self.calls.append(
                {
                    "fileId": fileId,
                    "addParents": addParents,
                    "removeParents": removeParents,
                }
            )
            return FakeUpdateRequest(fileId)

    class FakeBatch:
        def __init__(self, callback: object) -> None:
            self.callback = callback
            self.requests: list[tuple[str, FakeUpdateRequest]] = []

        def add(self, request: FakeUpdateRequest, request_id: str) -> None:
            self.requests.append((request_id, request))

        def execute(self) -> None:
            for request_id, request in self.requests:
                self.callback(request_id, {"id": request.file_id}, None)

    class FakeService:
        def __init__(self) -> None:
            self.file_resource = FakeFiles()
            self.batches: list[FakeBatch] = []

        def files(self) -> FakeFiles:
            return self.file_resource

        def new_batch_http_request(self, callback: object) -> FakeBatch:
            batch = FakeBatch(callback)
            self.batches.append(batch)
            return batch

    updates = [
        RenameUpdate(
            position=index + 1,
            total=101,
            file_id=str(index),
            row_numbers=str(index + 3),
            new_name=f"receipt-{index}.pdf",
            add_parent_id="destination-folder" if index == 0 else None,
            remove_parent_id="intake-folder" if index == 0 else None,
        )
        for index in range(101)
    ]
    service = FakeService()

    result = apply_rename_batches(service, updates, execute_with_retry)

    assert result.changed == 101
    assert result.failed == 0
    assert [len(batch.requests) for batch in service.batches] == [100, 1]
    assert service.file_resource.calls[0] == {
        "fileId": "0",
        "addParents": "destination-folder",
        "removeParents": "intake-folder",
    }


def test_read_google_sheet_reads_values_and_receipt_hyperlinks() -> None:
    class FakeRequest:
        def execute(self) -> dict[str, object]:
            return {
                "sheets": [
                    {
                        "data": [
                            {
                                "startRow": 2,
                                "startColumn": 0,
                                "rowData": [
                                    {
                                        "values": [
                                            {
                                                "effectiveValue": {
                                                    "numberValue": 46276
                                                }
                                            },
                                            {},
                                            {
                                                "effectiveValue": {
                                                    "stringValue": "Vendor"
                                                }
                                            },
                                            {},
                                            {},
                                            {},
                                            {},
                                            {
                                                "effectiveValue": {
                                                    "numberValue": -12.5
                                                }
                                            },
                                            {},
                                            {},
                                            {
                                                "hyperlink": (
                                                    "https://drive.google.com/file/"
                                                    "d/file-id/view"
                                                )
                                            },
                                        ]
                                    }
                                ],
                            }
                        ]
                    }
                ]
            }

    class FakeSpreadsheets:
        def __init__(self) -> None:
            self.request_arguments: dict[str, object] = {}

        def get(self, **_: object) -> FakeRequest:
            self.request_arguments = _
            return FakeRequest()

    class FakeService:
        def __init__(self) -> None:
            self.sheets = FakeSpreadsheets()

        def spreadsheets(self) -> FakeSpreadsheets:
            return self.sheets

    service = FakeService()
    rows = read_google_sheet(service, "spreadsheet-id", "Ledger")

    assert rows == [
        {
            "_row_number": "3",
            "A": "46276",
            "B": "",
            "C": "Vendor",
            "D": "",
            "E": "",
            "F": "",
            "G": "",
            "H": "-12.5",
            "I": "",
            "J": "",
            "K": "https://drive.google.com/file/d/file-id/view",
        }
    ]
    assert service.sheets.request_arguments["fields"] == (
        "sheets(data(startRow,startColumn,"
        "rowData(values(formattedValue,effectiveValue,hyperlink))))"
    )


def test_make_receipt_prefix_cleans_filename_parts() -> None:
    assert (
        make_receipt_prefix(date(2026, 1, 2), "A/B Co.", -12.5)
        == "2026-01-02 - A B Co - 12.50"
    )


def test_make_renamed_filename_keeps_existing_human_description() -> None:
    filename = make_renamed_filename(
        "2026-09-02 - Toronto Hydro - 91.35",
        "2026-09-01 unit 01 hydro.pdf",
    )

    assert filename == "2026-09-01 - Toronto Hydro - 91.35 - unit 01 hydro.pdf"


def test_make_renamed_filename_normalizes_a_valid_slash_date() -> None:
    filename = make_renamed_filename(
        "2026-09-02 - Toronto Hydro - 91.35",
        "2026/09/01 - september unit 01.pdf",
    )

    assert filename == "2026-09-01 - Toronto Hydro - 91.35 - september unit 01.pdf"


def test_make_renamed_filename_uses_ledger_date_when_existing_date_is_invalid() -> None:
    filename = make_renamed_filename(
        "2026-09-02 - Toronto Hydro - 91.35",
        "2026-09-31 - september unit 01.pdf",
    )

    assert filename == "2026-09-02 - Toronto Hydro - 91.35 - september unit 01.pdf"


def test_make_renamed_filename_uses_ledger_date_when_filename_has_no_date() -> None:
    filename = make_renamed_filename(
        "2026-09-02 - Toronto Hydro - 91.35",
        "september unit 01.pdf",
    )

    assert filename == "2026-09-02 - Toronto Hydro - 91.35 - september unit 01.pdf"


def test_description_from_existing_filename_removes_prior_generated_prefix() -> None:
    assert description_from_existing_filename(
        "2026-09-01 — Toronto Hydro — 91.35 — unit 01 hydro.pdf"
    ) == "unit 01 hydro.pdf"


def test_description_from_existing_filename_removes_plain_hyphen_prefix() -> None:
    assert description_from_existing_filename(
        "2026-09-01 - Toronto Hydro - 91.35 - unit 01 hydro.pdf"
    ) == "unit 01 hydro.pdf"


def test_make_renamed_filename_handles_an_extensionless_decimal_amount() -> None:
    filename = make_renamed_filename(
        "2026-06-30 - Home Depot - 900.79",
        "2026-06-30 - Home Depot - 900.79 - airconditioning for unit 04",
    )

    assert filename == (
        "2026-06-30 - Home Depot - 900.79 - airconditioning for unit 04"
    )


def test_make_renamed_filename_preserves_an_arbitrary_extension() -> None:
    filename = make_renamed_filename(
        "2026-01-02 - Vendor - 12.50",
        "2026-01-01 receipt description.xyz",
    )

    assert filename == "2026-01-01 - Vendor - 12.50 - receipt description.xyz"


def test_create_rename_plans_sums_rows_with_same_receipt() -> None:
    rows = [
        LedgerRow(3, date(2026, 2, 3), "Exterminator", -50, "Pest control", "same"),
        LedgerRow(4, date(2026, 2, 3), "Exterminator", -50, "", "same"),
    ]

    plans = create_rename_plans(rows)

    assert len(plans) == 1
    assert plans[0].row_numbers == (3, 4)
    assert plans[0].proposed_prefix == "2026-02-03 - Exterminator - 100.00"


def test_create_rename_plans_rejects_ambiguous_duplicate_link() -> None:
    rows = [
        LedgerRow(3, date(2026, 2, 3), "One", -50, "", "same"),
        LedgerRow(4, date(2026, 2, 4), "Two", -50, "", "same"),
    ]

    with pytest.raises(ValueError, match="incompatible"):
        create_rename_plans(rows)


class _FakeRefreshError(Exception):
    pass


class _FakeCredentials:
    def __init__(
        self,
        *,
        scopes: set[str],
        expired: bool = False,
        refresh_token: str | None = None,
    ):
        self._scopes = scopes
        self.expired = expired
        self.refresh_token = refresh_token
        self.refresh_requests: list[object] = []

    def has_scopes(self, required_scopes: object) -> bool:
        return set(required_scopes).issubset(self._scopes)

    def refresh(self, request: object) -> None:
        self.refresh_requests.append(request)
        raise _FakeRefreshError()


def _load_credentials(
    path: Path,
    loaded_paths: list[Path],
    credentials: _FakeCredentials,
) -> _FakeCredentials:
    loaded_paths.append(path)
    return credentials
