"""The ``ez-naip download`` command."""

from __future__ import annotations

import signal
import shutil
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from time import monotonic
from types import FrameType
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
    DockerRun,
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
from .run_log import RunLog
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


@contextmanager
def _docker_signal_guard(docker_run: DockerRun) -> Iterator[None]:
    """Force container cleanup before normal signal handling unwinds workers."""
    previous_handlers: dict[int, object] = {}

    def terminate(signum: int, frame: FrameType | None) -> None:
        docker_run.terminate()
        previous = previous_handlers[signum]
        if callable(previous):
            previous(signum, frame)
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)

    handled_signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        handled_signals.append(signal.SIGHUP)
    for handled_signal in handled_signals:
        previous = signal.getsignal(handled_signal)
        if previous == signal.SIG_IGN:
            continue
        previous_handlers[handled_signal] = previous
        signal.signal(handled_signal, terminate)

    try:
        yield
    finally:
        for handled_signal, previous in previous_handlers.items():
            signal.signal(handled_signal, previous)


@contextmanager
def _worker_pool(
    max_workers: int,
    thread_name_prefix: str,
    docker_run: DockerRun | None,
) -> Iterator[ThreadPoolExecutor]:
    """Stop containers before waiting for workers after an abnormal exit."""
    pool = ThreadPoolExecutor(
        max_workers=max_workers,
        thread_name_prefix=thread_name_prefix,
    )
    try:
        yield pool
    except BaseException:
        if docker_run is not None:
            docker_run.terminate()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)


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
        help="JPEG quality for intermediate and final GeoTIFFs",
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
    log_file: Optional[Path] = typer.Option(
        None,
        "--log-file",
        dir_okay=False,
        help="Append per-file timings and detailed errors to this log file",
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
    try:
        run_log = RunLog(log_file)
    except OSError as exc:
        console.print(f"[red]Cannot open log file {log_file}: {exc}[/red]")
        raise typer.Exit(1)

    if run_log.path is not None:
        console.print(f"Writing detailed log to [bold]{run_log.path}[/bold].")

    with run_log:
        run_log.configuration(
            ez_naip_version=__version__,
            state=state.upper(),
            years=year if year else "all",
            product=product.value if product else "best available",
            output=output_dir,
            temp_dir=temp_dir if temp_dir is not None else "default",
            no_convert=no_convert,
            dry_run=dry_run,
            keep_zip=keep_zip,
            keep_sid=keep_sid,
            keep_src=keep_src,
            jpeg_quality=jpeg_quality,
            t_srs=t_srs if t_srs is not None else "source",
            warp_memory_mb=warp_memory,
            gdal_cachemax_mb=gdal_cachemax,
            gdal_image=gdal_image,
            workers=workers,
            convert_workers=convert_workers,
        )
        docker_run = DockerRun()
        try:
            with _docker_signal_guard(docker_run):
                _execute_download(
                    state=state,
                    year=year,
                    product=product,
                    output_dir=output_dir,
                    temp_dir=temp_dir,
                    keep_zip=keep_zip,
                    keep_sid=keep_sid,
                    keep_src=keep_src,
                    no_convert=no_convert,
                    dry_run=dry_run,
                    jpeg_quality=jpeg_quality,
                    t_srs=t_srs,
                    warp_memory=warp_memory,
                    workers=workers,
                    convert_workers=convert_workers,
                    gdal_image=gdal_image,
                    gdal_cachemax=gdal_cachemax,
                    refresh=refresh,
                    yes=yes,
                    run_log=run_log,
                    docker_run=docker_run,
                )
        except BaseException:
            cleanup_error = docker_run.terminate()
            if docker_run.launched:
                if cleanup_error is None:
                    run_log.info("docker_cleanup status=complete")
                else:
                    run_log.error(
                        "docker_cleanup status=failed "
                        f"error={cleanup_error!r}"
                    )
                    console.print(
                        f"[yellow]Docker cleanup failed: {cleanup_error}[/yellow]"
                    )
            raise


def _execute_download(
    *,
    state: str,
    year: list[int] | None,
    product: Product | None,
    output_dir: str,
    temp_dir: Path | None,
    keep_zip: bool,
    keep_sid: bool,
    keep_src: bool,
    no_convert: bool,
    dry_run: bool,
    jpeg_quality: int,
    t_srs: str | None,
    warp_memory: int,
    workers: int,
    convert_workers: int,
    gdal_image: str,
    gdal_cachemax: int,
    refresh: bool,
    yes: bool,
    run_log: RunLog,
    docker_run: DockerRun,
) -> None:
    """Validate and execute a download command with an active run log."""
    state = _validate_state(state)

    output_store: OutputStore | None = None
    if not dry_run:
        try:
            output_store = OutputStore.from_url(output_dir)
        except StorageError as exc:
            run_log.exception("output_store status=failed", exc)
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
        run_log.error("selection status=failed reason=\"no matching datasets\"")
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
    run_log.matched(len(records), len(records_by_year), total)
    if dry_run:
        _print_matches(records, total)
        run_log.info("run mode=dry_run status=complete")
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
            run_log.error(
                "confirmation status=failed reason=\"--yes required for "
                "non-interactive download over 50 GB\""
            )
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
                run_log.exception("preflight status=failed", exc)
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
            run_log=run_log,
            docker_run=docker_run,
        )
    except StorageError as exc:
        run_log.exception("workflow status=failed", exc)
        console.print(f"[red]{exc}[/red]")
        if output_store.is_remote:
            console.print(f"[yellow]Local staging retained at {work_root}[/yellow]")
        raise typer.Exit(1)
    if failures:
        run_log.error(
            f"workflow status=failed failed_archives={len(failures)}"
        )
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
            run_log.exception("staging_cleanup status=failed", exc)
            console.print(
                f"[red]Outputs were uploaded, but local staging cleanup failed: "
                f"{exc}[/red]"
            )
            console.print(f"[yellow]Local staging remains at {work_root}[/yellow]")
            raise typer.Exit(1)
    run_log.info(
        f"workflow status=complete archives={len(records)} "
        f"years={len(records_by_year)}"
    )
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
    run_log: RunLog | None = None,
    docker_run: DockerRun | None = None,
) -> list[tuple[str, str]]:
    """Download one year at a time, then convert its archives in parallel."""
    destination = output_store or OutputStore.from_url(output_dir)
    if no_convert and destination.is_remote:
        raise StorageError("--no-convert requires a local output directory")

    records_for_year = _workflow_records(records_by_year)
    stages = DOWNLOAD_ONLY_STAGES if no_convert else CONVERSION_STAGES
    if destination.is_remote:
        stages += (UPLOAD_STAGE,)
    workflow_log = run_log or RunLog(None)
    stage_names = {stage.key: stage.heading for stage in stages}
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

    def start_stage(record: CcmRecord, stage: str) -> None:
        row_key = _record_key(record)
        previous = dashboard.stage_state(row_key, stage)
        dashboard.start_stage(row_key, stage)
        current = dashboard.stage_state(row_key, stage)
        if previous != current and current == "running":
            workflow_log.stage_started(
                row_key,
                record.filename,
                stage,
                stage_names[stage],
            )

    def complete_stage(record: CcmRecord, stage: str, seconds: float) -> None:
        row_key = _record_key(record)
        previous = dashboard.stage_state(row_key, stage)
        dashboard.complete_stage(row_key, stage, seconds)
        current = dashboard.stage_state(row_key, stage)
        if previous != current and current == "complete":
            workflow_log.stage_completed(
                row_key,
                record.filename,
                stage,
                stage_names[stage],
                seconds,
            )

    def skip_stage(record: CcmRecord, stage: str, note: str) -> None:
        row_key = _record_key(record)
        previous = dashboard.stage_state(row_key, stage)
        dashboard.skip_stage(row_key, stage, note)
        current = dashboard.stage_state(row_key, stage)
        if previous != current and current == "skipped":
            workflow_log.stage_skipped(
                row_key,
                record.filename,
                stage,
                stage_names[stage],
                note,
            )

    def skip_file(record: CcmRecord, note: str) -> None:
        for stage_spec in stages:
            skip_stage(record, stage_spec.key, note)

    def fail(record: CcmRecord, exc: BaseException, stage: str | None = None) -> None:
        failures.append((record.filename, str(exc)))
        row_key = _record_key(record)
        failed_stage = dashboard.fail_file(row_key, stage)
        workflow_log.file_failed(
            row_key,
            record.filename,
            failed_stage,
            stage_names.get(failed_stage) if failed_stage is not None else None,
            exc,
        )

    def fetch(record: CcmRecord, archive_path: Path) -> Path:
        if archive_path.exists():
            skip_stage(record, "download", "cached")
            return archive_path

        start_stage(record, "download")
        started = monotonic()
        downloaded = download_zip(record, archive_path)
        complete_stage(record, "download", monotonic() - started)
        return downloaded

    def download_only(record: CcmRecord, workdir: Path) -> Path:
        extract_dir = workdir / record.basename
        existing = sorted(extract_dir.rglob("*.[sS][iI][dD]"))
        if existing:
            skip_stage(record, "download", "resume")
            skip_stage(record, "extract", "resume")
            return existing[0]

        archive = fetch(record, workdir / record.filename)
        start_stage(record, "extract")
        started = monotonic()
        sid_path = extract_sid(archive, extract_dir)
        extract_seconds = monotonic() - started
        if not keep_zip:
            archive.unlink(missing_ok=True)
        complete_stage(record, "extract", extract_seconds)
        return sid_path

    def conversion_event(
        record: CcmRecord,
        stage: str,
        event: StageEvent,
        seconds: float | None,
    ) -> None:
        if event == "started":
            start_stage(record, stage)
        elif event == "completed":
            complete_stage(record, stage, seconds or 0.0)
        else:
            skip_stage(record, stage, "resume")

    def reconcile_conversion(
        record: CcmRecord, timings: list[tuple[str, float]]
    ) -> None:
        row_key = _record_key(record)
        measured = dict(timings)
        for stage in ("decode", "nearblack", "cog"):
            if dashboard.stage_state(row_key, stage) in {"complete", "skipped"}:
                continue
            if stage in measured:
                complete_stage(record, stage, measured[stage])
            else:
                skip_stage(record, stage, "resume")

    def convert_record(
        record: CcmRecord, output: Path, relative: str
    ) -> list[tuple[str, float]]:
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
                record, stage, event, seconds
            ),
            docker_run=docker_run,
        )
        reconcile_conversion(record, timings)
        if destination.is_remote:
            start_stage(record, "upload")
            upload_seconds = destination.publish(output, relative)
            cleanup_conversion(
                conversion_paths(record, output), remove_output=True
            )
            timings.append(("upload", upload_seconds))
            complete_stage(record, "upload", upload_seconds)
        return timings

    with dashboard:
        for selected_year, records in records_for_year.items():
            workdir = output_dir / str(selected_year) / state.lower()
            workdir.mkdir(parents=True, exist_ok=True)

            if no_convert:
                with _worker_pool(workers, "download", docker_run) as pool:
                    futures = {
                        pool.submit(download_only, record, workdir): record
                        for record in records
                    }
                    for future in as_completed(futures):
                        record = futures[future]
                        try:
                            future.result()
                            workflow_log.file_completed(
                                _record_key(record), record.filename
                            )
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
                    skip_file(record, "cached")
                    workflow_log.file_completed(
                        _record_key(record), record.filename, "cached"
                    )
                else:
                    pending.append((record, output, relative))

            ready: list[tuple[CcmRecord, Path, str]] = []
            with _worker_pool(workers, "download", docker_run) as pool:
                downloads = {}
                for record, output, relative in pending:
                    paths = conversion_paths(record, output)
                    if output.exists():
                        skip_stage(record, "download", "resume")
                        ready.append((record, output, relative))
                    elif needs_archive(paths):
                        downloads[pool.submit(fetch, record, paths.archive)] = (
                            record,
                            output,
                            relative,
                        )
                    else:
                        skip_stage(record, "download", "resume")
                        ready.append((record, output, relative))
                for future in as_completed(downloads):
                    record, output, relative = downloads[future]
                    try:
                        future.result()
                        ready.append((record, output, relative))
                    except Exception as exc:
                        fail(record, exc, "download")

            with _worker_pool(
                convert_workers,
                "convert",
                docker_run,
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
                        workflow_log.file_completed(
                            _record_key(record), record.filename
                        )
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
