"""The ``ez-naip download`` command."""

from __future__ import annotations

import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from enum import Enum
from pathlib import Path
from time import monotonic
from typing import Optional

import typer
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from . import __version__
from .box_client import BoxClient
from .catalog import CcmRecord, human_size
from .converter import (
    DEFAULT_GDAL_CACHEMAX,
    DEFAULT_GDAL_IMAGE,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_WARP_MEMORY,
    ConversionError,
    StageEvent,
    cleanup_conversion,
    convert,
    conversion_paths,
    extract_sid,
    needs_archive,
    preflight,
)
from .dashboard import (
    CONVERSION_STAGES,
    DOWNLOAD_ONLY_STAGES,
    UPLOAD_STAGE,
    WorkflowDashboard,
)
from .downloader import download_zip
from .fips import VALID_STATES
from .resolver import resolve
from .storage import OutputStore, StorageError

app = typer.Typer(
    name="ez-naip",
    help="Download and convert USDA NAIP county mosaics from the NRCS Box share.",
    add_completion=False,
    no_args_is_help=True,
)
console = Console()

CONFIRM_THRESHOLD_BYTES = 50 * 1024**3


class Product(str, Enum):
    m = "m"  # 4-band multispectral
    n = "n"  # natural color
    c = "c"  # color infrared


def _validate_state(state: str) -> str:
    state = state.upper()
    if state not in VALID_STATES:
        raise typer.BadParameter(
            f"Unknown state: {state}. Use a 2-letter USPS abbreviation."
        )
    return state


def _validate_output_options(
    output_store: OutputStore,
    *,
    no_convert: bool,
    keep_zip: bool,
    keep_sid: bool,
    keep_src: bool,
) -> None:
    """Reject options whose retained files have no remote destination."""
    if output_store.is_local:
        return
    if no_convert:
        raise typer.BadParameter(
            "--no-convert requires a local output directory",
            param_hint="-o/--output-dir",
        )
    keep_options = [
        option
        for option, enabled in (
            ("--keep-zip", keep_zip),
            ("--keep-sid", keep_sid),
            ("--keep-src", keep_src),
        )
        if enabled
    ]
    if keep_options:
        joined = ", ".join(keep_options)
        raise typer.BadParameter(
            f"{joined} cannot be used with cloud output; only final COGs "
            "are uploaded",
            param_hint="-o/--output-dir",
        )


def _remove_staging_tree(path: Path) -> None:
    """Remove a completed cloud run's private scratch tree."""
    if path.exists():
        shutil.rmtree(path)
    try:
        path.parent.rmdir()
    except OSError:
        pass


def _resolve_records(
    client: BoxClient,
    state: str,
    years: list[int] | None,
    product: Product | None,
) -> list[CcmRecord]:
    with Progress(
        SpinnerColumn(),
        TextColumn("{task.description}"),
        console=console,
        transient=True,
    ) as spinner:
        task = spinner.add_task("Resolving datasets...", total=None)
        return resolve(
            client,
            state=state,
            years=years,
            product=product.value if product else None,
            progress=lambda message: spinner.update(task, description=message),
        )


@app.command()
def download(
    state: str = typer.Option(
        ..., "--state", "-s", help="2-letter state (one state per run)"
    ),
    year: Optional[list[int]] = typer.Option(
        None,
        "--year",
        "-y",
        help="Acquisition year, repeatable; omit to download all years on Box",
    ),
    product: Optional[Product] = typer.Option(
        None,
        "--product",
        "-p",
        help="Product: m, n, or c. Default: best available per year "
        "(4-band, else natural color, else CIR)",
    ),
    output_dir: str = typer.Option(
        "naip",
        "-o",
        "--output-dir",
        "--output",
        help="Local output directory or fsspec cloud URL",
    ),
    temp_dir: Optional[Path] = typer.Option(
        None,
        "--temp-dir",
        envvar="EZNAIP_TEMP_DIR",
        file_okay=False,
        help="Local scratch parent for cloud output (env EZNAIP_TEMP_DIR)",
    ),
    keep_zip: bool = typer.Option(False, "--keep-zip", help="Keep downloaded zips"),
    keep_sid: bool = typer.Option(
        False, "--keep-sid", help="Keep extracted MrSID files after conversion"
    ),
    keep_src: bool = typer.Option(
        False,
        "--keep-src",
        help="Keep decoded and nearblack intermediate GeoTIFFs under src/",
    ),
    no_convert: bool = typer.Option(
        False, "--no-convert", help="Download and extract only; skip GDAL processing"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="List matching datasets and total size, then exit"
    ),
    jpeg_quality: int = typer.Option(
        DEFAULT_JPEG_QUALITY,
        "--jpeg-quality",
        min=1,
        max=100,
        help="JPEG quality for nearblack and final COG outputs",
    ),
    t_srs: Optional[str] = typer.Option(
        None,
        "--t-srs",
        help="Reproject final COGs to this CRS (for example, EPSG:5070)",
    ),
    warp_memory: int = typer.Option(
        DEFAULT_WARP_MEMORY,
        "--warp-memory",
        min=64,
        help="gdalwarp working buffer (-wm), MB, per conversion worker",
    ),
    workers: int = typer.Option(
        2, "--workers", min=1, max=8, help="Concurrent downloads"
    ),
    convert_workers: int = typer.Option(
        2,
        "--convert-workers",
        min=1,
        max=16,
        help="Concurrent GDAL pipelines",
    ),
    gdal_image: str = typer.Option(
        DEFAULT_GDAL_IMAGE,
        "--gdal-image",
        help="Docker image with the MrSID driver (env EZNAIP_GDAL_IMAGE)",
    ),
    gdal_cachemax: int = typer.Option(
        DEFAULT_GDAL_CACHEMAX,
        "--gdal-cachemax",
        min=64,
        help="GDAL block cache per conversion, MB",
    ),
    refresh: bool = typer.Option(
        False, "--refresh", help="Ignore the cached Box catalog"
    ),
    yes: bool = typer.Option(
        False, "--yes", help="Skip the large-download confirmation"
    ),
) -> None:
    """Download one state's NAIP archives and produce one COG per archive.

    Every archive is decoded with the MrSID-enabled image, passed through
    nearblack with a dataset mask, then warped to a JPEG-compressed COG.
    """
    state = _validate_state(state)

    output_store: OutputStore | None = None
    if not dry_run:
        try:
            output_store = OutputStore.from_url(output_dir)
        except StorageError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        _validate_output_options(
            output_store,
            no_convert=no_convert,
            keep_zip=keep_zip,
            keep_sid=keep_sid,
            keep_src=keep_src,
        )

    client = BoxClient(refresh=refresh)
    try:
        records = _resolve_records(client, state, year, product)
    finally:
        client.close()

    if not records:
        console.print("[red]No matching NAIP datasets found.[/red]")
        raise typer.Exit(1)

    records_by_year: dict[int, list[CcmRecord]] = {}
    for record in records:
        records_by_year.setdefault(record.year, []).append(record)
    records = [
        record
        for selected_year in sorted(records_by_year)
        for record in records_by_year[selected_year]
    ]

    total = sum(record.size_bytes or 0 for record in records)
    if dry_run:
        _print_matches(records, total)
        return

    assert output_store is not None
    staging_scope = "\n".join(
        sorted(f"{record.year}/{record.basename}" for record in records)
    )
    work_root = output_store.staging_path(temp_dir, state, staging_scope)

    console.print(
        f"Matched [bold]{len(records)}[/bold] dataset(s) across "
        f"[bold]{len(records_by_year)}[/bold] year(s), "
        f"[bold]{human_size(total)}[/bold] to download."
    )
    if total > CONFIRM_THRESHOLD_BYTES and not yes:
        if not sys.stdin.isatty():
            console.print(
                "[red]Download exceeds 50 GB; re-run with --yes to proceed.[/red]"
            )
            raise typer.Exit(1)
        typer.confirm("Continue?", abort=True)

    if not no_convert:
        with console.status("Checking Docker + GDAL images..."):
            try:
                preflight(gdal_image)
            except ConversionError as exc:
                console.print(f"[red]{exc}[/red]")
                raise typer.Exit(1)

    if output_store.is_remote:
        console.print(f"Using local staging directory [bold]{work_root}[/bold].")

    try:
        failures = _run_workflow(
            records_by_year,
            state=state,
            output_dir=work_root,
            no_convert=no_convert,
            keep_zip=keep_zip,
            keep_sid=keep_sid,
            keep_src=keep_src,
            jpeg_quality=jpeg_quality,
            t_srs=t_srs,
            warp_memory=warp_memory,
            gdal_image=gdal_image,
            gdal_cachemax=gdal_cachemax,
            workers=workers,
            convert_workers=convert_workers,
            output_store=output_store,
        )
    except StorageError as exc:
        console.print(f"[red]{exc}[/red]")
        if output_store.is_remote:
            console.print(f"[yellow]Local staging retained at {work_root}[/yellow]")
        raise typer.Exit(1)
    if failures:
        console.print(f"[red]{len(failures)} archive(s) failed:[/red]")
        for label, error in failures:
            console.print(f"  [red]{label}[/red]: {error}")
        if output_store.is_remote:
            console.print(f"[yellow]Local staging retained at {work_root}[/yellow]")
        raise typer.Exit(1)

    if output_store.is_remote:
        try:
            _remove_staging_tree(work_root)
        except OSError as exc:
            console.print(
                f"[red]Outputs were uploaded, but local staging cleanup failed: "
                f"{exc}[/red]"
            )
            console.print(f"[yellow]Local staging remains at {work_root}[/yellow]")
            raise typer.Exit(1)
    console.print(
        f"[green]Done: {len(records_by_year)} year(s) of {state} in {output_dir}[/green]"
    )


def _print_matches(records: list[CcmRecord], total: int) -> None:
    table = Table(title=f"{len(records)} matching NAIP dataset(s)")
    table.add_column("Year")
    table.add_column("State")
    table.add_column("Product")
    table.add_column("County FIPS")
    table.add_column("Filename")
    table.add_column("Size", justify="right")
    shown = records[:40]
    for record in shown:
        product = "m→n" if record.rgb_from_m else (record.product or "?")
        table.add_row(
            str(record.year),
            record.state,
            product,
            record.county_fips or "?",
            record.filename,
            human_size(record.size_bytes),
        )
    console.print(table)
    if len(records) > len(shown):
        console.print(f"... and {len(records) - len(shown)} more")
    console.print(f"Total download size: [bold]{human_size(total)}[/bold]")


def _record_key(record: CcmRecord) -> str:
    return f"{record.year}/{record.basename}"


def _workflow_records(
    records_by_year: dict[int, list[CcmRecord]],
) -> dict[int, list[CcmRecord]]:
    """Deduplicate records per year while preserving their selected order."""
    return {
        selected_year: list(
            {
                record.basename: record
                for record in records_by_year[selected_year]
            }.values()
        )
        for selected_year in sorted(records_by_year)
    }


def _run_workflow(
    records_by_year: dict[int, list[CcmRecord]],
    state: str,
    output_dir: Path,
    no_convert: bool,
    keep_zip: bool,
    keep_sid: bool,
    keep_src: bool,
    jpeg_quality: int,
    t_srs: str | None,
    warp_memory: int,
    gdal_image: str,
    gdal_cachemax: int,
    workers: int,
    convert_workers: int,
    output_store: OutputStore | None = None,
) -> list[tuple[str, str]]:
    """Download one year at a time, then convert its archives in parallel."""
    destination = output_store or OutputStore.from_url(output_dir)
    if no_convert and destination.is_remote:
        raise StorageError("--no-convert requires a local output directory")

    records_for_year = _workflow_records(records_by_year)
    stages = DOWNLOAD_ONLY_STAGES if no_convert else CONVERSION_STAGES
    if destination.is_remote:
        stages += (UPLOAD_STAGE,)
    dashboard = WorkflowDashboard(
        [
            (_record_key(record), record.filename)
            for records in records_for_year.values()
            for record in records
        ],
        stages,
        console=console,
    )
    failures: list[tuple[str, str]] = []

    def fail(record: CcmRecord, exc: BaseException, stage: str | None = None) -> None:
        failures.append((record.filename, str(exc)))
        dashboard.fail_file(_record_key(record), stage)

    def fetch(record: CcmRecord, archive_path: Path) -> Path:
        row_key = _record_key(record)
        if archive_path.exists():
            dashboard.skip_stage(row_key, "download", "cached")
            return archive_path

        dashboard.start_stage(row_key, "download")
        started = monotonic()
        try:
            downloaded = download_zip(record, archive_path)
        except Exception:
            dashboard.fail_file(row_key, "download")
            raise
        dashboard.complete_stage(row_key, "download", monotonic() - started)
        return downloaded

    def download_only(record: CcmRecord, workdir: Path) -> Path:
        row_key = _record_key(record)
        extract_dir = workdir / record.basename
        existing = sorted(extract_dir.rglob("*.[sS][iI][dD]"))
        if existing:
            dashboard.skip_stage(row_key, "download", "resume")
            dashboard.skip_stage(row_key, "extract", "resume")
            return existing[0]

        archive = fetch(record, workdir / record.filename)
        dashboard.start_stage(row_key, "extract")
        started = monotonic()
        try:
            sid_path = extract_sid(archive, extract_dir)
        except Exception:
            dashboard.fail_file(row_key, "extract")
            raise
        extract_seconds = monotonic() - started
        if not keep_zip:
            archive.unlink(missing_ok=True)
        dashboard.complete_stage(row_key, "extract", extract_seconds)
        return sid_path

    def conversion_event(
        row_key: str,
        stage: str,
        event: StageEvent,
        seconds: float | None,
    ) -> None:
        if event == "started":
            dashboard.start_stage(row_key, stage)
        elif event == "completed":
            dashboard.complete_stage(row_key, stage, seconds or 0.0)
        else:
            dashboard.skip_stage(row_key, stage, "resume")

    def reconcile_conversion(
        row_key: str, timings: list[tuple[str, float]]
    ) -> None:
        measured = dict(timings)
        for stage in ("decode", "nearblack", "cog"):
            if dashboard.stage_state(row_key, stage) in {"complete", "skipped"}:
                continue
            if stage in measured:
                dashboard.complete_stage(row_key, stage, measured[stage])
            else:
                dashboard.skip_stage(row_key, stage, "resume")

    def convert_record(
        record: CcmRecord, output: Path, relative: str
    ) -> list[tuple[str, float]]:
        row_key = _record_key(record)
        timings = convert(
            record,
            output,
            image=gdal_image,
            jpeg_quality=jpeg_quality,
            t_srs=t_srs,
            warp_memory=warp_memory,
            cachemax=gdal_cachemax,
            keep_zip=keep_zip or destination.is_remote,
            keep_sid=keep_sid or destination.is_remote,
            keep_src=keep_src or destination.is_remote,
            on_stage=lambda stage, event, seconds: conversion_event(
                row_key, stage, event, seconds
            ),
        )
        reconcile_conversion(row_key, timings)
        if destination.is_remote:
            dashboard.start_stage(row_key, "upload")
            try:
                upload_seconds = destination.publish(output, relative)
                cleanup_conversion(
                    conversion_paths(record, output), remove_output=True
                )
            except Exception:
                dashboard.fail_file(row_key, "upload")
                raise
            timings.append(("upload", upload_seconds))
            dashboard.complete_stage(row_key, "upload", upload_seconds)
        return timings

    with dashboard:
        for selected_year, records in records_for_year.items():
            workdir = output_dir / str(selected_year) / state.lower()
            workdir.mkdir(parents=True, exist_ok=True)

            if no_convert:
                with ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix="download"
                ) as pool:
                    futures = {
                        pool.submit(download_only, record, workdir): record
                        for record in records
                    }
                    for future in as_completed(futures):
                        record = futures[future]
                        try:
                            future.result()
                        except Exception as exc:
                            fail(record, exc)
                continue

            targets = [
                (
                    record,
                    workdir / f"{record.basename}.tif",
                    f"{selected_year}/{state.lower()}/{record.basename}.tif",
                )
                for record in records
            ]
            pending: list[tuple[CcmRecord, Path, str]] = []
            for record, output, relative in targets:
                if destination.exists(relative):
                    dashboard.skip_file(_record_key(record), "cached")
                else:
                    pending.append((record, output, relative))

            ready: list[tuple[CcmRecord, Path, str]] = []
            with ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="download"
            ) as pool:
                downloads = {}
                for record, output, relative in pending:
                    paths = conversion_paths(record, output)
                    if output.exists():
                        dashboard.skip_stage(
                            _record_key(record), "download", "resume"
                        )
                        ready.append((record, output, relative))
                    elif needs_archive(paths):
                        downloads[pool.submit(fetch, record, paths.archive)] = (
                            record,
                            output,
                            relative,
                        )
                    else:
                        dashboard.skip_stage(
                            _record_key(record), "download", "resume"
                        )
                        ready.append((record, output, relative))
                for future in as_completed(downloads):
                    record, output, relative = downloads[future]
                    try:
                        future.result()
                        ready.append((record, output, relative))
                    except Exception as exc:
                        fail(record, exc, "download")

            with ThreadPoolExecutor(
                max_workers=convert_workers, thread_name_prefix="convert"
            ) as pool:
                conversions = {
                    pool.submit(convert_record, record, output, relative): (
                        record,
                        output,
                        relative,
                    )
                    for record, output, relative in ready
                }
                for future in as_completed(conversions):
                    record, _output, _relative = conversions[future]
                    try:
                        future.result()
                    except Exception as exc:
                        fail(record, exc)
    return failures


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"ez-naip {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True
    ),
) -> None:
    pass


def main() -> None:
    app()


if __name__ == "__main__":
    main()
