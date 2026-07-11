"""Dockerized MrSID-to-COG conversion for downloaded NAIP archives.

Each archive follows one linear pipeline: extract the MrSID, decode it to a
JPEG-compressed GeoTIFF with ``klokantech/gdal``, mask its black collar with
``nearblack -setmask``, then warp the masked GeoTIFF to a JPEG-compressed COG.
The last two steps use a modern GDAL image because the MrSID image predates the
COG driver.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Callable, Literal
from uuid import uuid4

from .catalog import CcmRecord

DEFAULT_GDAL_IMAGE = os.environ.get("EZNAIP_GDAL_IMAGE", "klokantech/gdal")
MODERN_GDAL_IMAGE = os.environ.get(
    "EZNAIP_MODERN_IMAGE",
    os.environ.get("EZNAIP_COG_IMAGE", "ghcr.io/osgeo/gdal:ubuntu-small-latest"),
)
DEFAULT_GDAL_CACHEMAX = int(os.environ.get("EZNAIP_GDAL_CACHEMAX", "4000"))
DEFAULT_JPEG_QUALITY = 75
DEFAULT_WARP_MEMORY = int(os.environ.get("EZNAIP_WARP_MEMORY", "2048"))
DOCKER_RUN_LABEL = "org.eznaip.run_id"

Timings = list[tuple[str, float]]
StageEvent = Literal["started", "completed", "skipped"]
StageCallback = Callable[[str, StageEvent, float | None], None]


class ConversionError(Exception):
    """A Docker or GDAL conversion step failed."""

    def __init__(
        self,
        message: str,
        *,
        command: list[str] | None = None,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.command = tuple(command) if command is not None else None
        self.stdout = stdout
        self.stderr = stderr


def _process_error(
    cmd: list[str],
    what: str,
    returncode: int,
    stdout: str,
    stderr: str,
) -> ConversionError:
    tail = (stderr or stdout).strip()[-2000:]
    return ConversionError(
        f"{what} failed (exit {returncode}):\n{tail}",
        command=cmd,
        stdout=stdout,
        stderr=stderr,
    )


class DockerRun:
    """Label, track, and terminate containers owned by one CLI invocation."""

    def __init__(self, run_id: str | None = None) -> None:
        self.run_id = run_id or uuid4().hex
        self._lock = RLock()
        self._processes: set[subprocess.Popen[str]] = set()
        self._launched = False
        self._stopping = False
        self._cleanup_in_progress = False
        self._cleanup_error: str | None = None

    @property
    def label(self) -> str:
        return f"{DOCKER_RUN_LABEL}={self.run_id}"

    @property
    def launched(self) -> bool:
        with self._lock:
            return self._launched

    def options(self) -> list[str]:
        """Return ``docker run`` options identifying this invocation."""
        return ["--label", self.label]

    def run(self, cmd: list[str], what: str) -> str:
        """Run one labeled container while making its client interruptible."""
        with self._lock:
            if self._stopping:
                raise ConversionError(
                    f"{what} cancelled because ez-naip is stopping",
                    command=cmd,
                )
            try:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except OSError as exc:
                raise ConversionError(
                    f"Could not start {what}: {exc}",
                    command=cmd,
                ) from exc
            self._processes.add(process)
            self._launched = True

        try:
            stdout, stderr = process.communicate()
        finally:
            with self._lock:
                self._processes.discard(process)

        if process.returncode != 0:
            raise _process_error(
                cmd,
                what,
                process.returncode,
                stdout or "",
                stderr or "",
            )
        return stdout or ""

    def terminate(self) -> str | None:
        """Force-remove every container labeled for this invocation."""
        with self._lock:
            self._stopping = True
            if not self._launched:
                return self._cleanup_error
            if self._cleanup_in_progress:
                return self._cleanup_error
            self._cleanup_in_progress = True
            processes = list(self._processes)

        try:
            for process in processes:
                if process.poll() is None:
                    try:
                        process.terminate()
                    except OSError:
                        pass

            first_error = self._force_remove_labeled()
            for process in processes:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        process.kill()
                    except OSError:
                        pass
            second_error = self._force_remove_labeled()
            remaining, list_error = self._container_ids()

            if list_error is not None:
                cleanup_error = list_error
            elif remaining:
                cleanup_error = (
                    second_error
                    or first_error
                    or "Docker containers remain after forced cleanup: "
                    + ", ".join(remaining)
                )
            else:
                cleanup_error = None
            with self._lock:
                self._cleanup_error = cleanup_error
            return cleanup_error
        finally:
            with self._lock:
                self._cleanup_in_progress = False

    def _force_remove_labeled(self) -> str | None:
        container_ids, error = self._container_ids()
        if error is not None or not container_ids:
            return error
        try:
            result = subprocess.run(
                ["docker", "rm", "--force", *container_ids],
                capture_output=True,
                text=True,
            )
        except OSError as exc:
            return f"Could not force-remove ez-naip Docker containers: {exc}"
        if result.returncode == 0:
            return None
        detail = (result.stderr or result.stdout or "").strip()
        return f"Could not force-remove ez-naip Docker containers: {detail}"

    def _container_ids(self) -> tuple[list[str], str | None]:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "ps",
                    "--all",
                    "--quiet",
                    "--filter",
                    f"label={self.label}",
                ],
                capture_output=True,
                text=True,
            )
        except OSError as exc:
            return [], f"Could not list ez-naip Docker containers: {exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            return [], f"Could not list ez-naip Docker containers: {detail}"
        return [line for line in result.stdout.splitlines() if line], None


@dataclass(frozen=True)
class ConversionPaths:
    """Final and resumable intermediate paths for one archive."""

    archive: Path
    extract_dir: Path
    decoded: Path
    masked: Path
    output: Path


def conversion_paths(record: CcmRecord, output: Path) -> ConversionPaths:
    src_dir = output.parent / "src"
    return ConversionPaths(
        archive=src_dir / record.filename,
        extract_dir=src_dir / record.basename,
        decoded=src_dir / f"{record.basename}.decoded.tif",
        masked=src_dir / f"{record.basename}.nearblack.tif",
        output=output,
    )


def needs_archive(paths: ConversionPaths) -> bool:
    """Whether conversion cannot resume from an extracted or TIFF stage."""
    return (
        not paths.decoded.exists()
        and not paths.masked.exists()
        and _find_sid(paths.extract_dir) is None
    )


def _mrsid_platform_args() -> list[str]:
    # klokantech/gdal is amd64-only; force emulation on ARM hosts.
    if platform.machine().lower() not in ("x86_64", "amd64"):
        return ["--platform", "linux/amd64"]
    return []


def _run(cmd: list[str], what: str) -> str:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as exc:
        raise ConversionError(
            f"Could not start {what}: {exc}",
            command=cmd,
        ) from exc
    if result.returncode != 0:
        raise _process_error(
            cmd,
            what,
            result.returncode,
            result.stdout or "",
            result.stderr or "",
        )
    return result.stdout or ""


def _docker(
    workdir: Path,
    image: str,
    args: list[str],
    *,
    mrsid_image: bool = False,
    docker_run: DockerRun | None = None,
) -> list[str]:
    # :z relabels the mount for SELinux hosts and is ignored elsewhere.
    platform_args = _mrsid_platform_args() if mrsid_image else []
    return [
        "docker",
        "run",
        "--rm",
        *(docker_run.options() if docker_run is not None else []),
        *platform_args,
        "-v",
        f"{workdir.resolve()}:/data:z",
        image,
        *args,
    ]


def _ensure_image(image: str, platform_args: list[str]) -> None:
    have = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
    if have.returncode != 0:
        _run(["docker", "pull", *platform_args, image], f"docker pull {image}")


def preflight(image: str = DEFAULT_GDAL_IMAGE) -> None:
    """Verify Docker and both GDAL images are available."""
    if shutil.which("docker") is None:
        raise ConversionError(
            "docker not found on PATH. Install Docker, or use --no-convert to "
            "download without GeoTIFF conversion."
        )
    _run(["docker", "info"], "docker info (is the Docker daemon running?)")
    _ensure_image(image, _mrsid_platform_args())
    if MODERN_GDAL_IMAGE != image:
        _ensure_image(MODERN_GDAL_IMAGE, [])


def _find_sid(extract_dir: Path) -> Path | None:
    sids = sorted(extract_dir.rglob("*.[sS][iI][dD]"))
    return sids[0] if sids else None


def extract_sid(zip_path: Path, extract_dir: Path) -> Path:
    """Extract an archive and return its MrSID path, resuming if extracted."""
    existing = _find_sid(extract_dir)
    if existing is not None:
        return existing
    extract_dir.parent.mkdir(parents=True, exist_ok=True)
    part_dir = extract_dir.with_name(f"{extract_dir.name}.part")
    shutil.rmtree(part_dir, ignore_errors=True)
    try:
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(part_dir)
    except zipfile.BadZipFile as exc:
        shutil.rmtree(part_dir, ignore_errors=True)
        raise ConversionError(f"{zip_path.name} is not a valid zip file") from exc
    except Exception:
        shutil.rmtree(part_dir, ignore_errors=True)
        raise
    sid_path = _find_sid(part_dir)
    if sid_path is None:
        shutil.rmtree(part_dir, ignore_errors=True)
        raise ConversionError(f"No .sid file found inside {zip_path.name}")
    sid_relative = sid_path.relative_to(part_dir)
    shutil.rmtree(extract_dir, ignore_errors=True)
    part_dir.replace(extract_dir)
    return extract_dir / sid_relative


def _container_path(workdir: Path, path: Path) -> str:
    try:
        relative = path.resolve().relative_to(workdir.resolve())
    except ValueError as exc:
        raise ConversionError(f"{path} is outside the conversion directory") from exc
    return f"/data/{relative.as_posix()}"


def _remove_dataset(path: Path) -> None:
    for candidate in (
        path,
        Path(f"{path}.aux.xml"),
        Path(f"{path}.msk"),
        Path(f"{path}.ovr"),
    ):
        candidate.unlink(missing_ok=True)


def _finish_output(part: Path, output: Path) -> None:
    part.replace(output)
    part_aux = Path(f"{part}.aux.xml")
    if part_aux.exists():
        part_aux.replace(Path(f"{output}.aux.xml"))


def _run_output(
    cmd: list[str],
    what: str,
    part: Path,
    output: Path,
    docker_run: DockerRun | None = None,
) -> float:
    _remove_dataset(part)
    started = time.monotonic()
    try:
        if docker_run is None:
            _run(cmd, what)
        else:
            docker_run.run(cmd, what)
        _finish_output(part, output)
    except Exception:
        _remove_dataset(part)
        raise
    return time.monotonic() - started


def _uses_ycbcr(record: CcmRecord) -> bool:
    """Whether conversion produces a three-band color intermediate."""
    return record.rgb_from_m or record.product in {"n", "c"}


def _jpeg_options(jpeg_quality: int, *, ycbcr: bool) -> list[str]:
    options = [
        "-co",
        "COMPRESS=JPEG",
        "-co",
        f"JPEG_QUALITY={jpeg_quality}",
    ]
    if ycbcr:
        options += [
            "-co",
            "PHOTOMETRIC=YCBCR",
            "-co",
            "INTERLEAVE=PIXEL",
        ]
    return options


def decode_mrsid(
    record: CcmRecord,
    paths: ConversionPaths,
    image: str = DEFAULT_GDAL_IMAGE,
    cachemax: int = DEFAULT_GDAL_CACHEMAX,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    docker_run: DockerRun | None = None,
) -> float:
    """Decode the archive's MrSID into a JPEG-compressed GeoTIFF."""
    workdir = paths.output.parent
    paths.decoded.parent.mkdir(parents=True, exist_ok=True)
    sid_path = extract_sid(paths.archive, paths.extract_dir)
    part = paths.decoded.with_name(f"{paths.decoded.name}.part")
    rgb_bands = ["-b", "1", "-b", "2", "-b", "3"] if record.rgb_from_m else []
    command = [
        "gdal_translate",
        "-of",
        "GTiff",
        *rgb_bands,
        "--config",
        "GDAL_CACHEMAX",
        str(cachemax),
        "-co",
        "TILED=YES",
        "-co",
        "BIGTIFF=IF_SAFER",
        *_jpeg_options(jpeg_quality, ycbcr=_uses_ycbcr(record)),
        _container_path(workdir, sid_path),
        _container_path(workdir, part),
    ]
    return _run_output(
        _docker(
            workdir,
            image,
            command,
            mrsid_image=True,
            docker_run=docker_run,
        ),
        f"gdal_translate {record.filename}",
        part,
        paths.decoded,
        docker_run,
    )


def mask_nearblack(
    paths: ConversionPaths,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    cachemax: int = DEFAULT_GDAL_CACHEMAX,
    *,
    ycbcr: bool = False,
    docker_run: DockerRun | None = None,
) -> float:
    """Mask the black collar and write a JPEG-compressed intermediate."""
    workdir = paths.output.parent
    part = paths.masked.with_name(f"{paths.masked.name}.part")
    command = [
        "nearblack",
        "-of",
        "GTiff",
        "-o",
        _container_path(workdir, part),
        "-setmask",
        "--config",
        "GDAL_CACHEMAX",
        str(cachemax),
        "--config",
        "GDAL_TIFF_INTERNAL_MASK",
        "YES",
        "-co",
        "TILED=YES",
        "-co",
        "BIGTIFF=IF_SAFER",
        *_jpeg_options(jpeg_quality, ycbcr=ycbcr),
        _container_path(workdir, paths.decoded),
    ]
    return _run_output(
        _docker(
            workdir,
            MODERN_GDAL_IMAGE,
            command,
            docker_run=docker_run,
        ),
        f"nearblack {paths.output.name}",
        part,
        paths.masked,
        docker_run,
    )


def warp_cog(
    paths: ConversionPaths,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    t_srs: str | None = None,
    warp_memory: int = DEFAULT_WARP_MEMORY,
    cachemax: int = DEFAULT_GDAL_CACHEMAX,
    docker_run: DockerRun | None = None,
) -> float:
    """Create the final JPEG COG, optionally reprojecting it."""
    workdir = paths.output.parent
    part = paths.output.with_name(f"{paths.output.name}.part")
    command = [
        "gdalwarp",
        "-overwrite",
        "-of",
        "COG",
        "-wm",
        str(warp_memory),
        "--config",
        "GDAL_CACHEMAX",
        str(cachemax),
        "--config",
        "GDAL_TIFF_INTERNAL_MASK",
        "YES",
        "-dstalpha",
        "-co",
        "BIGTIFF=IF_SAFER",
        "-co",
        "COMPRESS=JPEG",
        "-co",
        f"QUALITY={jpeg_quality}",
        "-co",
        "NUM_THREADS=ALL_CPUS",
    ]
    if t_srs:
        command += ["-t_srs", t_srs]
    command += [
        _container_path(workdir, paths.masked),
        _container_path(workdir, part),
    ]
    return _run_output(
        _docker(
            workdir,
            MODERN_GDAL_IMAGE,
            command,
            docker_run=docker_run,
        ),
        f"gdalwarp {paths.output.name}",
        part,
        paths.output,
        docker_run,
    )


def cleanup_conversion(
    paths: ConversionPaths,
    *,
    keep_zip: bool = False,
    keep_sid: bool = False,
    keep_src: bool = False,
    remove_output: bool = False,
) -> None:
    """Remove selected inputs, intermediates, and optionally the final COG."""
    if not keep_zip:
        paths.archive.unlink(missing_ok=True)
        paths.archive.with_name(f"{paths.archive.name}.part").unlink(missing_ok=True)
    if not keep_sid:
        shutil.rmtree(paths.extract_dir, ignore_errors=True)
        shutil.rmtree(
            paths.extract_dir.with_name(f"{paths.extract_dir.name}.part"),
            ignore_errors=True,
        )
    if not keep_src:
        for intermediate in (paths.decoded, paths.masked):
            _remove_dataset(intermediate)
            _remove_dataset(intermediate.with_name(f"{intermediate.name}.part"))
    if remove_output:
        _remove_dataset(paths.output)
        _remove_dataset(paths.output.with_name(f"{paths.output.name}.part"))
    try:
        paths.decoded.parent.rmdir()
    except OSError:
        pass


def _report_stage(
    callback: StageCallback | None,
    stage: str,
    event: StageEvent,
    seconds: float | None = None,
) -> None:
    if callback is not None:
        callback(stage, event, seconds)


def convert(
    record: CcmRecord,
    output: Path,
    image: str = DEFAULT_GDAL_IMAGE,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    t_srs: str | None = None,
    warp_memory: int = DEFAULT_WARP_MEMORY,
    cachemax: int = DEFAULT_GDAL_CACHEMAX,
    keep_zip: bool = False,
    keep_sid: bool = False,
    keep_src: bool = False,
    on_stage: StageCallback | None = None,
    docker_run: DockerRun | None = None,
) -> Timings:
    """Run the resumable decode -> nearblack -> COG pipeline for one record."""
    paths = conversion_paths(record, output)
    if paths.output.exists():
        for stage in ("decode", "nearblack", "cog"):
            _report_stage(on_stage, stage, "skipped")
        return []
    paths.output.parent.mkdir(parents=True, exist_ok=True)

    timings: Timings = []
    if paths.masked.exists():
        _report_stage(on_stage, "decode", "skipped")
        _report_stage(on_stage, "nearblack", "skipped")
    else:
        if paths.decoded.exists():
            _report_stage(on_stage, "decode", "skipped")
        else:
            _report_stage(on_stage, "decode", "started")
            seconds = decode_mrsid(
                record,
                paths,
                image=image,
                cachemax=cachemax,
                jpeg_quality=jpeg_quality,
                docker_run=docker_run,
            )
            timings.append(("decode", seconds))
            _report_stage(on_stage, "decode", "completed", seconds)

        _report_stage(on_stage, "nearblack", "started")
        seconds = mask_nearblack(
            paths,
            jpeg_quality,
            cachemax,
            ycbcr=_uses_ycbcr(record),
            docker_run=docker_run,
        )
        timings.append(("nearblack", seconds))
        _report_stage(on_stage, "nearblack", "completed", seconds)

    _report_stage(on_stage, "cog", "started")
    seconds = warp_cog(
        paths,
        jpeg_quality,
        t_srs,
        warp_memory,
        cachemax,
        docker_run,
    )
    timings.append(("cog", seconds))

    cleanup_conversion(
        paths,
        keep_zip=keep_zip,
        keep_sid=keep_sid,
        keep_src=keep_src,
    )
    _report_stage(on_stage, "cog", "completed", seconds)
    return timings
