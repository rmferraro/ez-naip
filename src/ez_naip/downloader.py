"""Streaming download of CCM zips from the Box shared-file endpoint."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

import httpx

from .box_client import USER_AGENT
from .catalog import CcmRecord

_MAX_ATTEMPTS = 3
_CHUNK = 1 << 20  # 1 MiB

ByteProgress = Callable[[int, int | None], None]  # (bytes_so_far, total or None)


class DownloadError(Exception):
    pass


def download_zip(
    record: CcmRecord,
    dest: Path,
    on_progress: ByteProgress | None = None,
) -> Path:
    """Download a record's zip to ``dest``. Skips if dest already exists.

    Streams to a .part file and renames on completion, so an interrupted run
    never leaves a truncated zip behind.
    """
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")

    last_exc: Exception | None = None
    for attempt in range(_MAX_ATTEMPTS):
        if attempt:
            time.sleep(2**attempt)
        try:
            _stream_to(record.download_url, part, on_progress)
            part.replace(dest)
            return dest
        except httpx.HTTPError as exc:
            last_exc = exc
    part.unlink(missing_ok=True)
    raise DownloadError(
        f"Failed to download {record.filename} after {_MAX_ATTEMPTS} attempts: {last_exc}"
    )


def _stream_to(url: str, part: Path, on_progress: ByteProgress | None) -> None:
    with httpx.stream(
        "GET",
        url,
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(60, read=300),
        follow_redirects=True,
    ) as resp:
        resp.raise_for_status()
        content_length = resp.headers.get("Content-Length")
        total = int(content_length) if content_length else None
        done = 0
        with open(part, "wb") as f:
            for chunk in resp.iter_bytes(_CHUNK):
                f.write(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(done, total)
