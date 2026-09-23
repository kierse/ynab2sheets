# ynab2sheets

Local tools for preparing a rental-property ledger from YNAB data. No financial
or Google credentials belong in this repository.

## Rename 2026 receipt files

`ynab2sheets rename` reads receipt links directly from the `Ledger` tab in a
Google Sheet and renames the linked Google Drive files. It changes only Drive
filenames; a Drive file's ID and existing share links remain the same.

It uses the current ledger columns: `A` date, `C` payee, `H` amount, `J`
comments/memo, and `K` Drive receipt link. One linked file used by multiple
same-date/same-payee rows is renamed once, using their summed amount. This
makes existing split receipts safe to process.

New names preserve the existing human-entered filename description and update
only the leading date, payee, and amount:

```text
YYYY-MM-DD - Payee - 123.45 - existing description.pdf
```

### Setup

1. Create a Google Cloud OAuth **Desktop app** client, enable the Google Drive
   and Google Sheets APIs, and download its client JSON somewhere outside this
   repository.
2. Create a virtual environment and install the project. Activation is
   convenient while developing, but is not required every time you run the
   command:

   ```sh
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -e .
   ```

3. Run a dry run. The first run opens a browser for Google authorization:

   ```sh
   ynab2sheets rename \
     --spreadsheet-id "your-google-spreadsheet-id" \
     --credentials "/path/to/google-oauth-client.json" \
     --token "/path/outside/repository/ynab2sheets-token.json" \
     --year 2026 \
     --sheet Ledger \
     --receipts-folder-id "your-2026-receipts-folder-id"
   ```

Review every `WOULD RENAME` line. The command does not change Drive unless you
add `--apply`:

```sh
ynab2sheets rename \
  --spreadsheet-id "your-google-spreadsheet-id" \
  --credentials "/path/to/google-oauth-client.json" \
  --token "/path/outside/repository/ynab2sheets-token.json" \
  --year 2026 \
  --sheet Ledger \
  --receipts-folder-id "your-2026-receipts-folder-id" \
  --apply
```

An XLSX export remains available as a fallback via `--ledger "/path/to/Ledger.xlsx"`.
Use either `--spreadsheet-id` or `--ledger`, not both.

`--receipts-folder-id` is required and must identify the selected year's parent
receipt folder. The command lists that folder and all subfolders once, uses the
returned filename metadata instead of one Drive read per receipt, and reports
linked receipts that are outside the configured folder.

If the virtual environment is not activated, run the command directly:

```sh
./.venv/bin/ynab2sheets --help
```

Add `--verbose` before the subcommand to show safe progress information while
troubleshooting:

```sh
ynab2sheets --verbose rename --spreadsheet-id "your-google-spreadsheet-id" ...
```

Drive requests retry transient timeouts and temporary API errors with bounded
exponential backoff. If an individual file still fails, the command continues
with the remaining files, reports the failure, and exits unsuccessfully. Rerun
the same command to resume; files renamed by an earlier attempt are unchanged.

When applying renames, Drive metadata updates are submitted in batches of up to
100 files, reducing network connection overhead.

If the token path exists but contains an empty or malformed file, the command
will tell you to delete that token file and rerun it. The browser authorization
flow will create a replacement token.

Install the development tools before running tests or linting:

```sh
python -m pip install pytest ruff
python -m pytest
ruff check .
```

## Upload local receipt files

`ynab2sheets upload` prepares one or more local receipts for a later YNAB sync,
then uploads them to the designated Drive intake folder. It derives
conservative defaults from each filename and prompts for the four required
filename parts.

```sh
ynab2sheets upload \
  --intake-folder-id "your-awaiting-import-folder-id" \
  --credentials "/path/to/google-oauth-client.json" \
  --token "/path/outside/repository/ynab2sheets-token.json" \
  "/path/to/first-receipt.pdf" \
  "/path/to/second-receipt.jpg"
```

For example, `2026/01/13 - Home Depot - bought some nails.pdf` supplies a
default date of `2026-01-13`, payee of `Home Depot`, and description of
`bought some nails.pdf`; cost remains blank and is required. Press Enter to
accept a displayed value, `s` to skip the current receipt, or `q` to stop with
no Drive changes.

The command previews its changes by default. Add `--apply` to confirm the
uploads. After each successful upload, it asks whether to move that local source
file to the operating system Trash; the default is no.

```sh
ynab2sheets upload \
  --intake-folder-id "your-awaiting-import-folder-id" \
  --credentials "/path/to/google-oauth-client.json" \
  --token "/path/outside/repository/ynab2sheets-token.json" \
  --apply \
  "/path/to/new-receipt.pdf"
```

## Intake files already in Drive

`ynab2sheets intake` handles files that are already in the designated Drive
intake folder—such as files uploaded from your phone. It uses the same naming
wizard, skips files that already follow the standard, and previews by default.
Use `--apply` to confirm its batch rename operation:

```sh
ynab2sheets intake \
  --intake-folder-id "your-awaiting-import-folder-id" \
  --credentials "/path/to/google-oauth-client.json" \
  --token "/path/outside/repository/ynab2sheets-token.json" \
  --apply
```

Remote renames use Drive batch requests.

## Commands

All operations use the single `ynab2sheets` entry point:

```text
ynab2sheets rename ...  Preview or apply receipt filename changes.
ynab2sheets intake ...  Interactively prepare receipts in a Drive intake folder.
ynab2sheets upload ...  Prepare and upload local receipts to that folder.
ynab2sheets sync        Reserved for the future YNAB-to-Sheets sync.
```

`sync` is intentionally registered but not implemented. Its data mapping and
update rules will be designed before it can change YNAB or Google Sheets data.
