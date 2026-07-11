"""Live tabular progress display for the download and conversion workflow."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import RLock
from typing import Literal

from rich.console import Console, Group, RenderableType
from rich.control import Control
from rich.live import Live
from rich.padding import Padding
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
)
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

StageState = Literal["pending", "running", "complete", "skipped", "failed"]


@dataclass(frozen=True)
class StageSpec:
    """Internal stage name and user-facing table heading."""

    key: str
    heading: str
    width: int | None = None


CONVERSION_STAGES = (
    StageSpec("download", "Download"),
    StageSpec("decode", "MrSID conversion", width=16),
    StageSpec("nearblack", "Nearblack"),
    StageSpec("cog", "Warp"),
)
DOWNLOAD_ONLY_STAGES = (
    StageSpec("download", "Download"),
    StageSpec("extract", "Extract"),
)
UPLOAD_STAGE = StageSpec("upload", "Upload")


@dataclass
class StageCell:
    state: StageState = "pending"
    seconds: float | None = None
    note: str | None = None
    spinner: Spinner | None = None


@dataclass
class FileRow:
    filename: str
    stages: dict[str, StageCell] = field(default_factory=dict)
    failed: bool = False

    @property
    def complete(self) -> bool:
        return not self.failed and all(
            cell.state in {"complete", "skipped"}
            for cell in self.stages.values()
        )


def format_duration(seconds: float) -> str:
    """Format a stage runtime compactly for a table cell."""
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, remainder = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{remainder:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


class WorkflowDashboard:
    """Thread-safe file-stage table with a single aggregate progress bar."""

    def __init__(
        self,
        files: list[tuple[str, str]],
        stages: tuple[StageSpec, ...],
        *,
        console: Console,
    ) -> None:
        self.console = console
        self.stages = stages
        self._lock = RLock()
        self._last_size = None
        self._use_alt_screen = (
            console.is_terminal
            and not console.is_dumb_terminal
            and not console.is_jupyter
        )
        self._rows: dict[str, FileRow] = {}
        for key, filename in files:
            if key in self._rows:
                raise ValueError(f"Duplicate dashboard row: {key}")
            self._rows[key] = FileRow(
                filename=filename,
                stages={stage.key: StageCell() for stage in stages},
            )

        total = len(self._rows) * len(stages)
        self._progress = Progress(
            TextColumn("[bold]Total[/bold]"),
            BarColumn(bar_width=None),
            MofNCompleteColumn(),
            TaskProgressColumn(),
            console=console,
            auto_refresh=False,
            expand=True,
        )
        self._task_id = self._progress.add_task("Total", total=total)
        self._live = Live(
            console=console,
            screen=self._use_alt_screen,
            get_renderable=self._render_live,
            refresh_per_second=8,
            transient=False,
            redirect_stdout=False,
            redirect_stderr=False,
            vertical_overflow="ellipsis",
        )

    def __enter__(self) -> "WorkflowDashboard":
        self._live.start(refresh=True)
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self._live.stop()
        if self._use_alt_screen:
            self.console.print(self.render())

    def refresh(self) -> None:
        """Immediately redraw the live dashboard."""
        self._live.refresh()

    @property
    def total_steps(self) -> int:
        task = self._progress.tasks[0]
        return int(task.total or 0)

    @property
    def completed_steps(self) -> int:
        return int(self._progress.tasks[0].completed)

    def stage_state(self, row_key: str, stage: str) -> StageState:
        with self._lock:
            return self._cell(row_key, stage).state

    def start_stage(self, row_key: str, stage: str) -> None:
        with self._lock:
            cell = self._cell(row_key, stage)
            if cell.state in {"complete", "skipped", "failed"}:
                return
            cell.state = "running"
            cell.seconds = None
            cell.note = None
            cell.spinner = Spinner("dots", style="cyan")

    def complete_stage(self, row_key: str, stage: str, seconds: float) -> None:
        with self._lock:
            cell = self._cell(row_key, stage)
            if cell.state in {"complete", "skipped"}:
                return
            should_advance = cell.state != "failed"
            cell.state = "complete"
            cell.seconds = seconds
            cell.note = None
            cell.spinner = None
            if should_advance:
                self._progress.advance(self._task_id)

    def skip_stage(
        self, row_key: str, stage: str, note: str = "cached"
    ) -> None:
        with self._lock:
            cell = self._cell(row_key, stage)
            if cell.state in {"complete", "skipped"}:
                return
            should_advance = cell.state != "failed"
            cell.state = "skipped"
            cell.seconds = None
            cell.note = note
            cell.spinner = None
            if should_advance:
                self._progress.advance(self._task_id)

    def skip_file(self, row_key: str, note: str = "cached") -> None:
        for stage in self.stages:
            self.skip_stage(row_key, stage.key, note)

    def fail_file(self, row_key: str, stage: str | None = None) -> str | None:
        """Mark a row failed and return the stage attributed to the failure."""
        with self._lock:
            row = self._row(row_key)
            row.failed = True
            failed_stage = stage if stage in row.stages else None
            failed_cell = (
                row.stages.get(failed_stage)
                if failed_stage is not None
                else None
            )
            if failed_cell is None or failed_cell.state in {"complete", "skipped"}:
                failed_stage = None
                failed_cell = None
                running = next(
                    (
                        (stage_key, cell)
                        for stage_key, cell in row.stages.items()
                        if cell.state == "running"
                    ),
                    None,
                )
                if running is not None:
                    failed_stage, failed_cell = running
            if failed_cell is not None and failed_cell.state not in {
                "complete",
                "skipped",
            }:
                failed_cell.state = "failed"
                failed_cell.seconds = None
                failed_cell.note = None
                failed_cell.spinner = None
            return failed_stage

    def render(self) -> RenderableType:
        with self._lock:
            table = Table(
                box=None,
                expand=True,
                padding=(0, 1),
                header_style="bold cyan",
            )
            table.add_column("", width=3, justify="center", no_wrap=True)
            table.add_column(
                "Filename",
                ratio=2,
                min_width=8,
                overflow="ellipsis",
                no_wrap=True,
            )
            for stage in self.stages:
                table.add_column(
                    stage.heading,
                    justify="center",
                    no_wrap=True,
                    width=stage.width,
                    min_width=stage.width or max(6, len(stage.heading)),
                    ratio=None if stage.width is not None else 1,
                )

            for row in self._rows.values():
                table.add_row(
                    self._render_checkbox(row),
                    Text(row.filename, overflow="ellipsis", no_wrap=True),
                    *(
                        self._render_cell(row.stages[stage.key])
                        for stage in self.stages
                    ),
                )
            return Padding(
                Group(table, self._progress.get_renderable()),
                (1, 2),
            )

    def _render_live(self) -> RenderableType:
        with self._lock:
            size = self.console.size
            resized = self._last_size is not None and size != self._last_size
            self._last_size = size
            dashboard = self.render()
            if self._use_alt_screen and resized:
                return Group(Control.clear(), dashboard)
            return dashboard

    def _row(self, row_key: str) -> FileRow:
        try:
            return self._rows[row_key]
        except KeyError as exc:
            raise KeyError(f"Unknown dashboard row: {row_key}") from exc

    def _cell(self, row_key: str, stage: str) -> StageCell:
        row = self._row(row_key)
        try:
            return row.stages[stage]
        except KeyError as exc:
            raise KeyError(f"Unknown dashboard stage: {stage}") from exc

    @staticmethod
    def _render_checkbox(row: FileRow) -> Text:
        if row.failed:
            return Text("[✗]", style="bold red")
        if row.complete:
            return Text("[✓]", style="bold green")
        return Text("[ ]", style="dim")

    @staticmethod
    def _render_cell(cell: StageCell) -> RenderableType:
        if cell.state == "running":
            return cell.spinner or Spinner("dots", style="cyan")
        if cell.state == "complete":
            return Text(format_duration(cell.seconds or 0.0), style="green")
        if cell.state == "skipped":
            return Text(cell.note or "cached", style="dim")
        if cell.state == "failed":
            return Text("failed", style="bold red")
        return Text("—", style="dim")
