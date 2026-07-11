# Repository Guidelines

## Project Structure & Module Organization

The Python package uses a `src` layout under `src/ez_naip/`. Keep Typer command wiring and workflow orchestration in `cli.py`; unauthenticated Box listing/cache behavior in `box_client.py`; filename metadata and selection in `catalog.py` and `resolver.py`; streaming HTTP downloads in `downloader.py`; and Docker/GDAL stages in `converter.py`. Tests mirror these modules in `tests/test_*.py`. Captured Box HTML belongs in `tests/fixtures/`, not in production code. Update `README.md` whenever command behavior, output layout, or environment variables change.

## Build, Test, and Development Commands

- `uv sync --extra dev` installs the locked project and pytest dependencies.
- `uv run ez-naip --help` shows the sole `download` subcommand.
- `uv run ez-naip download --help` lists download and conversion options.
- `uv run pytest` executes the complete unit test suite.
- `uv run pytest tests/test_converter.py -k nearblack` runs a focused subset.
- `uv build` creates wheel and source distributions in `dist/`.

Real conversion requires Docker and both configured GDAL images. Unit tests must mock Docker commands and network requests.

## Coding Style & Naming Conventions

Target Python 3.10 or newer. Follow PEP 8 with four-space indentation, grouped imports, and type hints at module boundaries. Use `snake_case` for modules, functions, and variables; `PascalCase` for classes and exceptions; and `UPPER_SNAKE_CASE` for constants. Keep the processing sequence explicit: download, MrSID decode, `nearblack -setmask`, then `gdalwarp -of COG`. Preserve atomic `.part` writes and resumable intermediate paths. No formatter or linter is configured; match the surrounding style.

## Testing Guidelines

Tests use pytest. Name files `test_<module>.py` and tests `test_<behavior>`. Prefer `tmp_path` and `monkeypatch`; never require live Box access, Docker, or large imagery. Assert generated GDAL arguments, image selection, cleanup, resume paths, and failure behavior. There is no enforced coverage threshold, but every changed branch should have regression coverage.

## Commit & Pull Request Guidelines

Commit one logical change at a time. Start every commit subject with a lowercase type followed by a colon and space, such as `docs:`, `fix:`, `feat:`, `bug:`, `refactor:`, `test:`, `chore:`, `build:`, `ci:`, `perf:`, `style:`, or `revert:`. Keep the rest of the subject imperative, no longer than 72 characters in total, and without a trailing period, such as `feat: simplify COG conversion pipeline`. Add a body after a blank line when the rationale, tradeoffs, or migration details are not obvious. Stage files deliberately; never commit secrets, local caches, virtual environments, or build artifacts. Run the relevant tests before committing, and do not rewrite shared history without coordination. Pull requests should explain user-visible changes, link related issues, list validation commands, and include representative CLI output. Call out dependency, Docker image, output-format, or compatibility changes explicitly.
