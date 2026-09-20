# Repository Guidelines

## Project Structure & Module Organization

This repository is currently an empty Python project. Keep application code in a
top-level `src/` package (for example, `src/ynab2sheets/`), tests in `tests/`,
and project configuration at the repository root. Put reusable fixtures in
`tests/conftest.py`; do not mix tests into production modules. Keep sample or
non-secret static data in `assets/` only when it is needed by the project.

## Build, Test, and Development Commands

Choose and document the project toolchain when it is introduced. A conventional
initial workflow is:

```sh
python -m venv .venv       # create an isolated environment
source .venv/bin/activate  # activate it on macOS/Linux
python -m pytest           # run the test suite
```

Run commands from the repository root. Add dependencies and canonical commands
to `pyproject.toml` and the README rather than relying on undocumented local
setup.

## Coding Style & Naming Conventions

Use Python 3, four-space indentation, type hints for public functions, and
clear, small modules. Follow PEP 8 naming: `snake_case` for files, functions,
and variables; `PascalCase` for classes; `UPPER_SNAKE_CASE` for constants.
Prefer explicit names such as `sync_budget()` over abbreviated names. Configure
a formatter and linter (for example, Ruff) in `pyproject.toml` before adding
project code, and run them before submitting changes.

## Testing Guidelines

Use `pytest` and name test files `test_<module>.py`; name tests
`test_<expected_behavior>()`. Cover normal behavior, API failures, and data
conversion edge cases. Keep tests deterministic: mock external YNAB and Google
Sheets calls, and never require live credentials to run the suite.

## Commit & Pull Request Guidelines

There is no commit history yet, so no established message convention exists.
Use concise imperative subjects, such as `Add budget export client`. Keep each
commit focused. Pull requests should explain the user-visible change, list test
commands run, link related issues when applicable, and include screenshots only
for UI or spreadsheet-layout changes.

## Security & Configuration

Never commit API tokens, OAuth client secrets, or exported financial data. Keep
local settings in ignored environment files (for example, `.env`) and provide a
sanitized `.env.example` documenting required variables.
