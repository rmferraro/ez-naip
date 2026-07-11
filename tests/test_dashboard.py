from io import StringIO

import pytest
from rich.console import Console

from ez_naip.dashboard import (
    CONVERSION_STAGES,
    DOWNLOAD_ONLY_STAGES,
    UPLOAD_STAGE,
    WorkflowDashboard,
    format_duration,
)


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0.04, "0.0s"),
        (1.25, "1.2s"),
        (12.6, "13s"),
        (64, "1m04s"),
        (3660, "1h01m"),
    ],
)
def test_format_duration_is_compact(seconds, expected):
    assert format_duration(seconds) == expected


def test_conversion_dashboard_tracks_stages_and_total_progress():
    output = StringIO()
    console = Console(file=output, width=110, color_system=None)
    dashboard = WorkflowDashboard(
        [("first", "first.zip"), ("second", "second.zip")],
        CONVERSION_STAGES,
        console=console,
    )

    dashboard.start_stage("first", "download")
    assert dashboard.stage_state("first", "download") == "running"
    assert dashboard.completed_steps == 0

    dashboard.complete_stage("first", "download", 1.25)
    dashboard.skip_stage("first", "decode", "resume")
    dashboard.complete_stage("first", "nearblack", 12.6)
    dashboard.complete_stage("first", "cog", 64)
    console.print(dashboard.render())

    rendered = output.getvalue()
    assert dashboard.total_steps == 8
    assert dashboard.completed_steps == 4
    assert "Filename" in rendered
    assert "MrSID" in rendered and "conversion" in rendered
    assert "Nearblack" in rendered and "Warp" in rendered
    assert "first.zip" in rendered
    assert "1.2s" in rendered
    assert "resume" in rendered
    assert "1m04s" in rendered
    assert "[✓]" in rendered
    assert "4/8" in rendered


def test_cloud_file_is_checked_only_after_upload_finishes():
    output = StringIO()
    console = Console(file=output, width=110, color_system=None)
    dashboard = WorkflowDashboard(
        [("first", "first.zip")],
        CONVERSION_STAGES + (UPLOAD_STAGE,),
        console=console,
    )
    for stage in CONVERSION_STAGES:
        dashboard.complete_stage("first", stage.key, 1.0)

    console.print(dashboard.render())
    assert "[✓]" not in output.getvalue()
    assert dashboard.completed_steps == 4

    output.seek(0)
    output.truncate()
    dashboard.start_stage("first", "upload")
    dashboard.complete_stage("first", "upload", 2.5)
    console.print(dashboard.render())

    rendered = output.getvalue()
    assert "Upload" in rendered
    assert "[✓]" in rendered
    assert "5/5" in rendered


def test_failure_marks_file_and_leaves_total_incomplete():
    output = StringIO()
    console = Console(file=output, width=100, color_system=None)
    dashboard = WorkflowDashboard(
        [("first", "first.zip")],
        CONVERSION_STAGES,
        console=console,
    )
    dashboard.complete_stage("first", "download", 1.0)
    dashboard.start_stage("first", "decode")
    failed_stage = dashboard.fail_file("first", "decode")
    console.print(dashboard.render())

    rendered = output.getvalue()
    assert failed_stage == "decode"
    assert dashboard.completed_steps == 1
    assert dashboard.stage_state("first", "decode") == "failed"
    assert "[✗]" in rendered
    assert "failed" in rendered
    assert "1/4" in rendered


def test_download_only_dashboard_uses_extract_stage():
    output = StringIO()
    console = Console(file=output, width=80, color_system=None)
    dashboard = WorkflowDashboard(
        [("first", "first.zip")],
        DOWNLOAD_ONLY_STAGES,
        console=console,
    )
    dashboard.skip_file("first", "cached")
    console.print(dashboard.render())

    rendered = output.getvalue()
    assert dashboard.completed_steps == dashboard.total_steps == 2
    assert "Download" in rendered
    assert "Extract" in rendered
    assert "Nearblack" not in rendered
    assert "[✓]" in rendered


def test_cloud_columns_preserve_mrsid_header_and_outer_padding():
    output = StringIO()
    console = Console(file=output, width=90, color_system=None)
    dashboard = WorkflowDashboard(
        [("first", "ortho_1-1_hm_s_oh001_2023_1.zip")],
        CONVERSION_STAGES + (UPLOAD_STAGE,),
        console=console,
    )
    console.print(dashboard.render())

    rendered = output.getvalue()
    header = next(line for line in rendered.splitlines() if "MrSID" in line)
    nonempty_lines = [line for line in rendered.splitlines() if line]
    assert "MrSID conversion" in header
    assert nonempty_lines[0].startswith("  ")
    assert rendered.splitlines()[0].strip() == ""
    assert rendered.splitlines()[-1].strip() == ""


def test_interactive_dashboard_clears_and_reflows_after_resize():
    output = StringIO()
    console = Console(
        file=output,
        force_terminal=True,
        width=100,
        height=20,
        color_system=None,
    )
    dashboard = WorkflowDashboard(
        [("first", "first.zip")],
        CONVERSION_STAGES,
        console=console,
    )

    with dashboard:
        dashboard.start_stage("first", "download")
        console.width = 72
        console.height = 25
        dashboard.refresh()

    rendered = output.getvalue()
    assert "\x1b[?1049h" in rendered
    assert "\x1b[2J" in rendered
    assert "\x1b[?1049l" in rendered
    assert rendered.rfind("\x1b[?1049l") < rendered.rfind("Filename")
