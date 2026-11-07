# ynab2sheets

Local tools for preparing a rental-property ledger from YNAB data. No financial
or Google credentials belong in this repository.

## Rename 2026 receipt files

`ynab2sheets rename` reads receipt links from a Google Sheets tab and renames
the linked Google Drive files. It changes only Drive filenames; a Drive file's
ID and existing share links remain the same. `--sheet-name` is required and
selects the Google Sheets tab or XLSX worksheet to read.

It uses the current ledger columns: `A` date, `C` payee, `H` amount, and `K`
Drive receipt link. Override any of them with `--date-column`,
`--payee-column`, `--amount-column`, or `--receipt-link-column`. One linked
file used by multiple same-date/same-payee rows is renamed once, using their
summed amount. This makes existing split receipts safe to process.

New names preserve the existing human-entered filename description and any
valid leading invoice date. When a filename has no valid leading date, Rename
uses the ledger transaction date instead. It always updates payee and amount:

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

3. Create the default local configuration file and fill in its placeholders:

   ```sh
   mkdir -p ~/.ynab2sheets
   cp config.example.toml ~/.ynab2sheets/config.toml
   ```

   The config contains paths and Google/YNAB IDs, not OAuth or YNAB token
   contents. It maps each receipt year to its Drive parent folder.
   Use `--config /another/path/config.toml` before the subcommand when you
   need a different configuration file.

4. Run a dry run. The first run opens a browser for Google authorization:

   ```sh
   ynab2sheets rename --year 2026 --sheet-name "Accountant View"
   ```

Review every `WOULD RENAME` line. The command does not change Drive unless you
add `--apply`:

```sh
ynab2sheets rename --year 2026 --sheet-name "Accountant View" --apply
```

The default columns describe the legacy ledger layout. The generated
`Accountant View` uses amount column `G` and receipt-link column `H`, so use:

```sh
ynab2sheets rename --year 2026 --sheet-name "Accountant View" \
  --amount-column G --receipt-link-column H
```

An XLSX export remains available as a fallback via `--file "/path/to/Ledger.xlsx"`.

The selected year's configured receipt folder must identify its parent receipt
folder. The command lists it and all subfolders once, uses the returned
filename metadata instead of one Drive read per receipt, and reports linked
receipts that are outside the configured folder.

If the virtual environment is not activated, run the command directly:

```sh
./.venv/bin/ynab2sheets --help
```

Add `--verbose` before the subcommand to show safe progress information while
troubleshooting:

```sh
ynab2sheets --verbose rename --year 2026 --sheet-name "Accountant View"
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

`ynab2sheets upload` prepares one or more local receipts for a later YNAB sync.
It derives conservative defaults from each filename, prompts for the four
required filename parts, then asks where to upload each receipt. `--year` is
required. The command displays the configured receipt-year folder and all of
its subfolders; select a number to upload directly to that folder. Press Enter
to use the designated Drive intake folder instead.

When several receipts share a date or payee, supply `--date` and/or `--payee`
to use them as editable defaults for every file in that upload:

```sh
ynab2sheets upload \
  --year 2026 \
  --date 2026-10-16 \
  --payee "Home Depot" \
  first-receipt.pdf second-receipt.pdf
```

```sh
ynab2sheets upload \
  --year 2026 \
  "/path/to/first-receipt.pdf" \
  "/path/to/second-receipt.jpg"
```

For example, `2026/01/13 - Home Depot - bought some nails.pdf` supplies a
default date of `2026-01-13`, payee of `Home Depot`, and description of
`bought some nails.pdf`; cost remains blank and is required. Press Enter to
accept a displayed value, `s` to skip the current receipt, or `q` to stop with
no Drive changes. When a filename has no usable date, the Date prompt defaults
to the current date.

The command previews its changes by default. Add `--apply` to confirm the
uploads. After each successful upload, it asks whether to move that local source
file to the operating system Trash; the default is yes.

```sh
ynab2sheets upload \
  --year 2026 \
  --apply \
  "/path/to/new-receipt.pdf"
```

## Intake files already in Drive

`ynab2sheets intake` handles files that are already in the designated Drive
intake folder—such as files uploaded from your phone. `--year` is required.
It uses the same naming wizard, then asks where to move each receipt in that
year's configured folder tree. Files that already follow the standard skip the
naming prompts but still ask for a destination. It previews all moves and
renames by default. Use `--apply` to confirm the batch update; that final
confirmation defaults to yes:

```sh
ynab2sheets intake \
  --year 2026 \
  --apply
```

Remote renames and moves use Drive batch requests.

## YNAB sync and Audit tab

`ynab2sheets sync` reads and validates rental transactions from YNAB. By
default it previews the number of rows that would be written; it does not
change Google Sheets. Put your YNAB personal access token as the only text in
the file configured by `ynab.access_token_path`, outside this repository.

The `ynab` configuration selects the rental budget and rental category-group
prefix:

```toml
[ynab]
access_token_path = "/path/to/ynab-access-token.txt"
budget_id = "your-rental-budget-id"
category_group_prefix = "🏠 10 Irene > "
# Optional permanent exclusions. Matching rows do not enter Audit or Accountant View.
ignore_category_group_prefixes = ["🏠 Other Property > "]
# Applies only to transactions categorized Ready to Assign.
ignore_ready_to_assign_payee_ids = ["another-property-payee-id"]
# Optional category IDs which use the same income and tenancy handling as
# Inflow: Ready to Assign. Look up an ID with `category-id`.
ready_to_assign_category_ids = ["another-ready-to-assign-category-id"]
```

Run a preflight with:

```sh
ynab2sheets sync
```

It fetches YNAB accounts, categories, and non-pending transactions from the
budget's first month onward, then keeps only approved, cleared or reconciled
entries in a category group beginning with the configured prefix. It also
recognizes positive `Inflow: Ready to Assign`
deposits, plus any category IDs listed in
`ynab.ready_to_assign_category_ids`, when a matching tenant is configured in
the `Tenancies` tab. Each
prospective Audit row includes its YNAB account and a transaction type derived
from the account type: checking, savings, and cash are `Debit`; credit cards are
`Credit`. Unsupported account types are reported without guessing. It expands
splits into prospective Audit rows, excludes transfers and configured
non-rental activity, and reports category-convention problems without guessing.
Category names may be either `Type 1` or `Type 1 > Type 2` with an optional
third schedule segment.

`Tenancies` is a human-owned tab. It maps the exact YNAB tenant payee to a unit
for an inclusive date range, so old transactions retain their historical tenant
assignment after a tenant moves out:

| Payee | Unit | Start Date | End Date |
| --- | --- | --- | --- |
| Joe Blow | 1 | 2025-01-01 | 2026-08-31 |
| Betty Boop | 1 | 2026-09-01 | |

Dates must use `YYYY-MM-DD`; use `Main` or a unit number from `1` through `4`.
The tool accepts a leading zero in the input, such as `01`, but always writes
unit numbers as `1` through `4`. A payee's date ranges must not overlap. The tab
is read on every sync, including a dry run, and is never cleared or rewritten.
An applied sync creates it with the header row if it is missing. Add the relevant
rows and run sync again. A positive Ready-to-Assign deposit with no effective
matching tenancy remains in Audit with a blank unit and an `Accountant View
Status` of `Needs tenancy mapping`; it is reported and excluded from Accountant
View rather than guessed. Its Audit row uses `Income` for Type 1, a blank Type
2, the tenant's original payee, and the YNAB memo unchanged.

`Manual Entries` is another human-owned tab for adjustments that have no YNAB
transaction, such as rent or hydro you have decided will not be collected:

| Date | Unit | Payee | Type 1 | Type 2 | Tag | Amount | Receipt URLs | Comments |
| --- | --- | --- | --- | --- | --- | ---: | --- | --- |
| 2026-10-01 | 1 | Joe Blow | Income | Unpaid Rent |  | -500.00 |  | October rent written off |

`Date`, `Unit`, `Payee`, `Type 1`, and `Amount` are required. Dates must use
`YYYY-MM-DD`; units use `Main` or `1` through `4`; Amount is signed, just as it
is in Accountant View. Enter a negative amount to offset income. `Type 2`,
Tag, Receipt URLs, and Comments are optional. Receipt URLs may be separated by
new lines. The tab is read and validated on every sync, including a dry run;
an applied sync creates it with headers when missing but never modifies it.

Add `--apply` to rebuild the sync-managed tabs:

- `Audit` contains only raw YNAB-derived data and is intentionally replaced on
  every applied sync; no human-maintained data belongs there. It includes each
  split child's own payee, category, memo, and amount. Split rows additionally
  retain the parent payee and total amount for receipt matching; those two
  fields are blank for ordinary transactions. Its `Receipt URLs` values are
  generated from automatic matches and Receipt Associations.
- `Annotations` contains only IDs with a manually maintained, nonblank `Tag`.
  Add either an Audit-row `YNAB Parent Transaction ID` to tag every child of a
  split, or a `YNAB Source ID` to tag only that source transaction. A source
  tag overrides an inherited parent tag. Its `Status` is managed by the tool:
  current IDs are `active`, while removed IDs remain `orphaned` so their tags
  are never silently lost. Clearing a tag removes its row on the next applied
  sync. An older `YNAB Parent Transaction ID` header is accepted once and
  upgraded to `YNAB Transaction ID` by the next applied sync. A squashed split
  must resolve to one common tag; use a parent tag or remove the parent ID from
  `Squashed` when individual child tags differ. Do not add other data to this
  tool-owned tab.
- `Accountant View` is rebuilt from Audit, active annotations, and Manual
  Entries. It follows the ledger's clean layout—date, unit, payee, types, tag,
  amount, and YNAB memo—without raw IDs or Audit-row links. It also includes
  generated receipt URLs and a machine-owned `Receipt Status`. For YNAB rows,
  the status is `Linked` when a receipt URL is present, `No receipt` when that
  status was explicitly recorded in Receipt Associations, and `Missing` when a
  negative transaction has neither. Manual Entries have a blank Receipt Status.
  Its Amount is signed as it is in YNAB. Rows are sorted newest-first; rows
  sharing a date retain their YNAB order, followed by Manual Entries for that
  date. To highlight only negative rows that still need a receipt, use this
  custom conditional-format formula for the Accountant View data range:
  `=AND($G2<0,$I2="Missing")`.

`Squashed` identifies the split transactions that should be consolidated in
Accountant View. Add only the parent transaction ID from
Audit's `YNAB Parent Transaction ID` column—never a child `YNAB Source ID`:

| YNAB Parent Transaction ID |
| --- |
| parent-transaction-id |

Sync never changes this tab. An ordinary split remains multiple Accountant View
rows. A listed split becomes one `Main` row only when every included child has
the same `Type 1`, `Type 2`, receipt status, receipt URL set, and tag. Otherwise
Sync reports a validation issue and omits it from Accountant View until
corrected.

An applied sync also creates the human-owned `Manual Entries` and `Receipt
Associations` tabs if they are missing, and creates `Squashed` when it is
missing. `Receipt Associations` has `YNAB Source ID`, `Receipt URL`, and
`Receipt Status` columns; add one row for each relationship. The same receipt
URL may appear in multiple rows and a transaction may appear in multiple rows.
To record that a source transaction needs no receipt, leave `Receipt URL` blank and enter `No
receipt` in `Receipt Status`; the transaction remains in both ledger views but
is excluded from receipt-matching diagnostics and its Accountant View Receipt
Status is `No receipt`. To omit a source transaction
from Accountant View, leave `Receipt URL` blank and enter `Ignored`. This keeps
the source transaction in Audit with `Accountant View Status` set to `Ignored`,
while excluding it from Accountant View, receipt matching, and receipt
diagnostics. Sync reads but never changes this tab: its links are combined with
automatic matches. An
association with an unknown source ID is reported as a validation issue. A
receipt link or `No receipt` status is authoritative: its source row is
excluded from automatic matching and unmatched-receipt reporting; linked Drive
files are also excluded from those reports. If removing a source's manual
resolution would make a receipt uniquely match it, both `sync` and
`match-receipts` emit a warning while preserving that resolution. `Ignored`
cannot be used on a source row belonging to a split listed in `Squashed`; Sync
fails before writing any Sheets data in that case.

Configured category-group prefixes permanently exclude matching activity from
both Audit and Accountant View. Configured Ready-to-Assign payee IDs do the
same only when the transaction is categorized Ready to Assign; a category-coded
expense with that payee is still processed. Use `payee-id` to obtain a stable
payee ID and `category-id` to obtain a stable category ID. The sync report
always includes exclusion counts; `--verbose` also
logs each skipped parent/source transaction ID and the matching rule. A category
group prefix is evaluated per split row; Ready-to-Assign payee exclusions apply
to the parent transaction.

During every sync, configured receipt-year folders are scanned for unambiguous
matches. The initial applied sync may ask you to reauthorize Google Sheets
access because it needs permission to write these tabs.

The preflight report includes a compact receipt-matching summary: automatic
matches, split matches, linked source rows, manual associations applied, and
counts of ambiguous, unmatched, or unusable items. Use `match-receipts` when
you need the detailed per-file report for one year.

```sh
ynab2sheets sync --apply
```

`sync` does not rename or move receipt files.

## Match receipt files to Audit transactions

After an applied sync, `ynab2sheets match-receipts` compares the current Audit
tab with every file in one configured receipt-year folder, including its
subfolders:

```sh
ynab2sheets sync --apply
ynab2sheets match-receipts --year 2026
```

This is a report-only command: it never changes Drive files, Sheet values, or
receipt links. It only considers outgoing Audit transactions. Each Audit source
row is a separate candidate using its own payee and amount. For a complete
split, it also adds a temporary whole-split candidate using the shared date plus
the YNAB parent payee and amount; a match to that candidate applies the receipt
to every child source row during sync. `match-receipts` checks YNAB's current
split structure before attempting this: if a child was ignored or otherwise is
not in Audit, it silently uses child-level matching only. It never combines or
replaces Audit rows.

A match requires an exact absolute amount, a normalized payee match (ignoring
casing, punctuation, and accents), and a receipt/YNAB date difference no
greater than the configured window. A receipt or transaction is reported as
ambiguous instead of guessed whenever it could be paired more than once.

Set the date window in the receipt configuration; three days is the default:

```toml
[receipts]
match_date_window_days = 3

[receipts.year_folders]
"2026" = "your-2026-receipts-folder-id"
```

Receipt files must have a filename from `intake` or `upload` containing a date,
payee, and amount, such as `2026-09-01 - Home Depot - 30.00 - nails.pdf`.
The report includes unusable filenames, unmatched receipt files, unmatched
Audit transactions, ambiguous matches, and Receipt Associations source IDs that
are not present in Audit. If a receipt cannot be matched automatically, add its
URL to Receipt Associations once for each relevant source ID. For a receipt
shared by multiple transactions or split children, repeat the same URL in those
rows.

## Resolve a YNAB payee ID

`ynab2sheets payee-id` prints the stable YNAB ID for one exact active,
non-transfer payee name. It writes only the ID to standard output, so it can be
used safely with shell command substitution:

```sh
payee_id=$(ynab2sheets payee-id "Home Depot")
```

If no exact payee exists, the command fails without changing YNAB. To explicitly
create a missing payee and print its ID, add `--create`:

```sh
payee_id=$(ynab2sheets payee-id --create "New Vendor")
```

`--create` performs the creation immediately; it is the explicit authorization
for this narrowly scoped YNAB write. Errors are written to standard error, so a
failed command cannot silently supply an error message as a payee ID.

## Resolve a YNAB category ID

`ynab2sheets category-id` prints the stable YNAB ID for one exact category
name. It writes only the ID to standard output, so it can be used safely with
shell command substitution:

```sh
category_id=$(ynab2sheets category-id "Ready to assign: Contingency")
```

If the same category name exists in multiple groups, it refuses to guess. Scope
the lookup to an exact group name:

```sh
category_id=$(ynab2sheets category-id --group "Ready to assign" "Contingency")
```

Use the resulting ID in `ynab.ready_to_assign_category_ids`. It remains valid
when the category is renamed.

## Set a YNAB payee on transactions

`ynab2sheets set-payee` uses an existing stable payee ID to update one or more
YNAB transactions. Pass IDs from Audit's `YNAB Source ID` column; the command
validates the target payee and every source ID first, then previews each change.
It does not write to YNAB unless you add `--apply`:

```sh
ynab2sheets set-payee \
  "payee-id" \
  "transaction-id-1" \
  "transaction-id-2"
```

Review the `WOULD SET PAYEE` lines, then apply the same command:

```sh
ynab2sheets set-payee \
  --apply \
  "payee-id" \
  "transaction-id-1" \
  "transaction-id-2"
```

It skips IDs that already have the target payee and refuses transfer
transactions. For a split, provide any child ID from Audit; the command resolves
it to the parent and updates only the parent payee. It never changes existing
child payees. Applied updates are sent to YNAB as one bulk request and must be
confirmed by YNAB before success is reported.

## Commands

All operations use the single `ynab2sheets` entry point:

```text
ynab2sheets rename ...  Preview or apply receipt filename changes.
ynab2sheets intake ...  Standardize and file receipts from a Drive intake folder.
ynab2sheets upload ...  Prepare and upload local receipts to a selected folder.
ynab2sheets sync        Preview or rebuild Audit, Annotations, and Accountant View.
ynab2sheets match-receipts --year YEAR
                       Report receipt/Audit matches without changing Drive or Sheets.
ynab2sheets payee-id    Print or explicitly create a YNAB payee ID.
ynab2sheets category-id Print a YNAB category ID.
ynab2sheets set-payee   Preview or set a payee on selected transactions.
```
