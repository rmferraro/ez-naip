"""Durable, human-readable logging for ``ez-naip download`` runs."""

from __future__ import annotations

import json
import logging
import shlex
import traceback
from datetime import datetime
from pathlib import Path
from threading import RLock
from time import monotonic
from types import TracebackType
from typing import Any


class _LocalIsoFormatter(logging.Formatter):
    """Format timestamps as local ISO 8601 values including the UTC offset."""

    def formatTime(  # noqa: N802 - logging defines this camelCase hook
        self,
        record: logging.LogRecord,
        datefmt: str | None = None,
    ) -> str:
        del datefmt
        return datetime.fromtimestamp(record.created).astimezone().isoformat(
            timespec="milliseconds"
        )


def _value(value: object) -> str:
    """Quote log field values so whitespace and newlines remain unambiguous."""
    return json.dumps(str(value), ensure_ascii=False)


class RunLog:
    """Optional file logger for run metadata, stage timings, and failures."""

    def __init__(self, path: Path | None) -> None:
        self.path = path.expanduser() if path is not None else None
        self._logger: logging.Logger | None = None
        self._handler: logging.FileHandler | None = None
        self._lock = RLock()
        self._stage_starts: dict[tuple[str, str], float] = {}

        if self.path is None:
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(
            self.path,
            mode="a",
            encoding="utf-8",
        )
        handler.setFormatter(
            _LocalIsoFormatter("%(asctime)s %(levelname)s %(message)s")
        )
        logger = logging.getLogger(f"ez_naip.run.{id(self)}")
        logger.handlers.clear()
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        self._handler = handler
        self._logger = logger

    @property
    def enabled(self) -> bool:
        return self._logger is not None

    def __enter__(self) -> "RunLog":
        self.info("run status=started")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        exc_traceback: TracebackType | None,
    ) -> None:
        if exc is None:
            self.info("run status=complete")
        elif hasattr(exc, "exit_code"):
            exit_code = getattr(exc, "exit_code", 1)
            self.warning(
                f"run status=failed exit_code={exit_code} "
                f"error_type={type(exc).__name__} error={_value(exc)}"
            )
        else:
            self.exception("run status=failed reason=unhandled_exception", exc)
        self.close()

    def close(self) -> None:
        """Flush and close the file handler, if logging is enabled."""
        with self._lock:
            if self._logger is None or self._handler is None:
                return
            self._handler.flush()
            self._logger.removeHandler(self._handler)
            self._handler.close()
            self._handler = None
            self._logger = None

    def info(self, message: str) -> None:
        self._write(logging.INFO, message)

    def warning(self, message: str) -> None:
        self._write(logging.WARNING, message)

    def error(self, message: str) -> None:
        self._write(logging.ERROR, message)

    def configuration(self, **options: Any) -> None:
        fields = " ".join(
            f"{name}={_value(value)}" for name, value in options.items()
        )
        self.info(f"run configuration {fields}")

    def matched(self, archive_count: int, year_count: int, total_bytes: int) -> None:
        self.info(
            "selection status=complete "
            f"archives={archive_count} years={year_count} "
            f"download_bytes={total_bytes}"
        )

    def stage_started(
        self,
        row_key: str,
        filename: str,
        stage: str,
        stage_name: str,
    ) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._stage_starts[(row_key, stage)] = monotonic()
        self.info(
            self._stage_fields(row_key, filename, stage, stage_name)
            + " status=started"
        )

    def stage_completed(
        self,
        row_key: str,
        filename: str,
        stage: str,
        stage_name: str,
        seconds: float,
    ) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._stage_starts.pop((row_key, stage), None)
        self.info(
            self._stage_fields(row_key, filename, stage, stage_name)
            + f" status=complete duration_seconds={seconds:.3f}"
        )

    def stage_skipped(
        self,
        row_key: str,
        filename: str,
        stage: str,
        stage_name: str,
        reason: str,
    ) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._stage_starts.pop((row_key, stage), None)
        self.info(
            self._stage_fields(row_key, filename, stage, stage_name)
            + f" status=skipped reason={_value(reason)}"
        )

    def file_failed(
        self,
        row_key: str,
        filename: str,
        stage: str | None,
        stage_name: str | None,
        exc: BaseException,
    ) -> None:
        if not self.enabled:
            return
        fields = self._file_fields(row_key, filename)
        if stage is not None:
            fields += f" stage={stage} stage_name={_value(stage_name or stage)}"
        else:
            fields += " stage=unknown stage_name=\"Unknown\""

        elapsed: float | None = None
        if stage is not None:
            with self._lock:
                started = self._stage_starts.pop((row_key, stage), None)
            if started is not None:
                elapsed = monotonic() - started
        if elapsed is not None:
            fields += f" duration_seconds={elapsed:.3f}"

        fields += (
            f" status=failed error_type={type(exc).__name__} "
            f"error={_value(exc)}"
        )
        self._write_exception(fields, exc)
        self._write_process_details(row_key, filename, stage, stage_name, exc)

    def file_completed(
        self,
        row_key: str,
        filename: str,
        reason: str | None = None,
    ) -> None:
        if not self.enabled:
            return
        fields = self._file_fields(row_key, filename) + " status=complete"
        if reason is not None:
            fields += f" reason={_value(reason)}"
        self.info(fields)

    def exception(self, message: str, exc: BaseException) -> None:
        """Log a caught exception and any attached process diagnostics."""
        if not self.enabled:
            return
        self._write_exception(message, exc)
        self._write_process_details(None, None, None, None, exc)

    def _write_exception(self, message: str, exc: BaseException) -> None:
        trace = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        ).rstrip()
        self.error(f"{message}\n{trace}")

    def _write_process_details(
        self,
        row_key: str | None,
        filename: str | None,
        stage: str | None,
        stage_name: str | None,
        exc: BaseException,
    ) -> None:
        prefix = "diagnostic"
        if row_key is not None and filename is not None:
            prefix = self._file_fields(row_key, filename)
        if stage is not None:
            prefix += f" stage={stage} stage_name={_value(stage_name or stage)}"

        command = getattr(exc, "command", None)
        if command:
            self.error(f"{prefix} command={_value(shlex.join(command))}")
        for stream_name in ("stdout", "stderr"):
            contents = getattr(exc, stream_name, None)
            if contents:
                self.error(f"{prefix} {stream_name}:\n{contents.rstrip()}")

    def _write(self, level: int, message: str) -> None:
        with self._lock:
            if self._logger is not None:
                self._logger.log(level, message)

    @staticmethod
    def _file_fields(row_key: str, filename: str) -> str:
        return f"archive={_value(filename)} archive_key={_value(row_key)}"

    @classmethod
    def _stage_fields(
        cls,
        row_key: str,
        filename: str,
        stage: str,
        stage_name: str,
    ) -> str:
        return (
            cls._file_fields(row_key, filename)
            + f" stage={stage} stage_name={_value(stage_name)}"
        )
