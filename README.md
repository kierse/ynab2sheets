# ynab2sheets

Local tools for preparing a rental-property ledger from YNAB data. No financial
or Google credentials belong in this repository.

## Rename 2026 receipt files

`ynab2sheets-rename-receipts` reads receipt links from the `Ledger` sheet of an
XLSX workbook and renames the linked Google Drive files. It changes only Drive
filenames; a Drive file's ID and existing share links remain the same.

It uses the current ledger columns: `A` date, `C` payee, `H` amount, `J`
comments/memo, and `K` Drive receipt link. One linked file used by multiple
same-date/same-payee rows is renamed once, using their summed amount. This
makes existing split receipts safe to process.

New names use this format:

```text
YYYY-MM-DD — Payee — 123.45 — memo.pdf
```

### Setup

1. Create a Google Cloud OAuth **Desktop app** client, enable the Google Drive
   API, and download its client JSON somewhere outside this repository.
2. Create and activate a virtual environment, then install the project:

   ```sh
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -e .
   ```

3. Run a dry run. The first run opens a browser for Google authorization:

   ```sh
   ynab2sheets-rename-receipts \
     --ledger "/path/to/Ledger.xlsx" \
     --credentials "/path/to/google-oauth-client.json" \
     --token "/path/outside/repository/ynab2sheets-token.json"
   ```

Review every `WOULD RENAME` line. The command does not change Drive unless you
add `--apply`:

```sh
ynab2sheets-rename-receipts \
  --ledger "/path/to/Ledger.xlsx" \
  --credentials "/path/to/google-oauth-client.json" \
  --token "/path/outside/repository/ynab2sheets-token.json" \
  --apply
```

Run tests with `python -m pytest` and lint with `ruff check .`.
