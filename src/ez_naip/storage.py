"""Local and fsspec-backed destinations for completed COGs."""

from __future__ import annotations

import hashlib
import posixpath
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import uuid4

from fsspec.core import url_to_fs
from fsspec.spec import AbstractFileSystem


class StorageError(Exception):
    """An output destination could not be inspected or written."""


@dataclass
class OutputStore:
    """An output root resolved to an fsspec filesystem and backend path."""

    url: str
    fs: AbstractFileSystem
    root: str
    protocols: tuple[str, ...]

    @classmethod
    def from_url(cls, url: str | Path) -> "OutputStore":
        """Resolve a local path or fsspec URL into an output store."""
        raw_url = str(url)
        try:
            fs, path = url_to_fs(raw_url)
        except Exception as exc:
            raise StorageError(
                f"Could not initialize output destination {raw_url!r}: {exc}"
            ) from exc

        protocol = fs.protocol
        if isinstance(protocol, str):
            protocols = (protocol,)
        else:
            protocols = tuple(protocol)
        root = path.rstrip("/")
        if path.startswith("/") and not root:
            root = "/"
        return cls(raw_url, fs, root, protocols)

    @property
    def is_local(self) -> bool:
        return bool(self.protocols) and all(
            protocol in {"file", "local"} for protocol in self.protocols
        )

    @property
    def is_remote(self) -> bool:
        return not self.is_local

    @property
    def local_path(self) -> Path:
        if not self.is_local:
            raise StorageError(f"{self.url!r} is not a local output destination")
        return Path(self.root)

    def path(self, relative: str) -> str:
        """Return a backend-native path below the configured output root."""
        relative_path = PurePosixPath(relative)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise StorageError(f"Output path must be relative: {relative!r}")
        normalized = relative_path.as_posix()
        return posixpath.join(self.root, normalized)

    def display_path(self, relative: str) -> str:
        separator = "" if self.url.endswith("/") else "/"
        return f"{self.url}{separator}{PurePosixPath(relative).as_posix()}"

    def exists(self, relative: str) -> bool:
        target = self.path(relative)
        try:
            return self.fs.exists(target)
        except Exception as exc:
            raise StorageError(
                f"Could not check output {self.display_path(relative)}: {exc}"
            ) from exc

    def staging_path(
        self, temp_dir: Path | None, state: str, scope: str = ""
    ) -> Path:
        """Return the stable local scratch path for a remote destination."""
        if self.is_local:
            return self.local_path
        base = temp_dir if temp_dir is not None else Path(tempfile.gettempdir())
        identity = f"{','.join(self.protocols)}:{self.root}\n{state.upper()}\n{scope}"
        digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
        return base / "ez-naip" / f"{state.lower()}-{digest}"

    def publish(self, local_path: Path, relative: str) -> float:
        """Safely publish one local file and return elapsed upload seconds.

        The upload first targets a unique temporary object. The temporary object
        is size-checked before promotion, and the final object is size-checked
        before the caller is allowed to remove the local file.
        """
        if self.is_local:
            return 0.0
        if not local_path.is_file():
            raise StorageError(f"Local COG is missing: {local_path}")

        expected_size = local_path.stat().st_size
        if expected_size <= 0:
            raise StorageError(f"Local COG is empty: {local_path}")

        target = self.path(relative)
        temporary = f"{target}.part-{uuid4().hex}"
        started = time.monotonic()
        try:
            if self.fs.exists(target):
                self._require_size(target, expected_size, relative)
                return time.monotonic() - started

            self.fs.put_file(str(local_path), temporary)
            self._require_size(temporary, expected_size, relative)
            self.fs.mv(temporary, target)
            self._require_size(target, expected_size, relative)
        except BaseException as exc:
            # Some backends can finish a promotion but fail while cleaning up
            # its source. Reconcile that case before reporting an upload error.
            if isinstance(exc, Exception) and self._has_size(
                target, expected_size
            ):
                self._discard(temporary)
                return time.monotonic() - started
            self._discard(temporary)
            if not isinstance(exc, Exception):
                raise
            if isinstance(exc, StorageError):
                raise
            raise StorageError(
                f"Could not publish {local_path.name} to "
                f"{self.display_path(relative)}: {exc}"
            ) from exc

        self._discard(temporary)
        return time.monotonic() - started

    def _require_size(self, path: str, expected: int, relative: str) -> None:
        try:
            actual = self.fs.size(path)
        except Exception as exc:
            raise StorageError(
                f"Could not verify output {self.display_path(relative)}: {exc}"
            ) from exc
        if actual != expected:
            raise StorageError(
                f"Size mismatch for {self.display_path(relative)}: "
                f"expected {expected} bytes, found {actual}"
            )

    def _has_size(self, path: str, expected: int) -> bool:
        try:
            return self.fs.exists(path) and self.fs.size(path) == expected
        except Exception:
            return False

    def _discard(self, path: str) -> None:
        try:
            if self.fs.exists(path):
                self.fs.rm(path)
        except Exception:
            # The primary upload result is more useful than a secondary cleanup
            # failure. UUID-suffixed objects are safe to remove manually later.
            pass
