from pathlib import Path
from uuid import uuid4

import pytest
import typer
from typer.testing import CliRunner

from ez_naip import cli
from ez_naip.catalog import CcmRecord
from ez_naip.converter import ConversionError
from ez_naip.run_log import RunLog
from ez_naip.storage import OutputStore, StorageError

runner = CliRunner()


@pytest.fixture
def dashboards(monkeypatch):
    created = []
    dashboard_class = cli.WorkflowDashboard

    def capture_dashboard(*args, **kwargs):
        dashboard = dashboard_class(*args, **kwargs)
        created.append(dashboard)
        return dashboard

    monkeypatch.setattr(cli, "WorkflowDashboard", capture_dashboard)
    return created


def record() -> CcmRecord:
    return CcmRecord(
        state="OH",
        year=2023,
        county_fips="39145",
        product="m",
        filename="ortho_1-1_hm_s_oh145_2023_1.zip",
        size_bytes=100,
        updated=None,
        box_file_id="1",
        download_url="https://example.com/1",
    )


def _record_key() -> str:
    return f"{record().year}/{record().basename}"


def test_root_exposes_only_download_command():
    result = runner.invoke(cli.app, ["--help"])

    assert result.exit_code == 0
    assert "download" in result.stdout
    assert "index" not in result.stdout


def test_docker_signal_guard_cleans_before_interrupt(monkeypatch):
    events: list[str] = []
    installed: dict[int, object] = {}

    class FakeDockerRun:
        def terminate(self):
            events.append("cleanup")

    def previous_handler(_signum, _frame):
        events.append("interrupt")
        raise KeyboardInterrupt

    def fake_getsignal(handled_signal):
        if handled_signal == cli.signal.SIGINT:
            return previous_handler
        return cli.signal.SIG_IGN

    def fake_signal(handled_signal, handler):
        installed[handled_signal] = handler

    monkeypatch.setattr(cli.signal, "getsignal", fake_getsignal)
    monkeypatch.setattr(cli.signal, "signal", fake_signal)

    with cli._docker_signal_guard(FakeDockerRun()):
        handler = installed[cli.signal.SIGINT]
        with pytest.raises(KeyboardInterrupt):
            handler(cli.signal.SIGINT, None)

    assert events == ["cleanup", "interrupt"]


def test_worker_pool_cleans_docker_before_waiting_on_abnormal_exit(monkeypatch):
    events: list[str] = []

    class FakeDockerRun:
        def terminate(self):
            events.append("cleanup")

    class FakeExecutor:
        def __init__(self, **_options):
            pass

        def shutdown(self, *, wait, cancel_futures=False):
            events.append(f"shutdown:{wait}:{cancel_futures}")

    monkeypatch.setattr(cli, "ThreadPoolExecutor", FakeExecutor)

    with pytest.raises(RuntimeError, match="unexpected"):
        with cli._worker_pool(2, "convert", FakeDockerRun()):
            raise RuntimeError("unexpected")

    assert events == ["cleanup", "shutdown:True:True"]


def test_download_cleans_docker_run_after_unexpected_error(monkeypatch):
    docker_runs = []

    class FakeDockerRun:
        launched = True

        def __init__(self):
            self.terminate_calls = 0
            docker_runs.append(self)

        def terminate(self):
            self.terminate_calls += 1
            return None

    monkeypatch.setattr(cli, "DockerRun", FakeDockerRun)
    monkeypatch.setattr(
        cli,
        "_execute_download",
        lambda **_options: (_ for _ in ()).throw(RuntimeError("unexpected")),
    )

    result = runner.invoke(cli.app, ["download", "--state", "OH"])

    assert result.exit_code == 1
    assert len(docker_runs) == 1
    assert docker_runs[0].terminate_calls == 1


def test_download_leaves_successful_docker_cleanup_to_rm(monkeypatch):
    docker_runs = []

    class FakeDockerRun:
        launched = True

        def __init__(self):
            self.terminate_calls = 0
            docker_runs.append(self)

        def terminate(self):
            self.terminate_calls += 1
            return None

    monkeypatch.setattr(cli, "DockerRun", FakeDockerRun)
    monkeypatch.setattr(cli, "_execute_download", lambda **_options: None)

    result = runner.invoke(cli.app, ["download", "--state", "OH"])

    assert result.exit_code == 0
    assert len(docker_runs) == 1
    assert docker_runs[0].terminate_calls == 0


def test_download_does_not_expose_removed_legacy_options():
    result = runner.invoke(cli.app, ["download", "--help"])

    assert result.exit_code == 0
    for option in ("--compression", "--buffer", "--county-file", "--cog"):
        assert option not in result.stdout


def test_download_help_describes_cloud_output_and_scratch_directory():
    result = runner.invoke(cli.app, ["download", "--help"])

    assert result.exit_code == 0
    assert "--output" in result.stdout
    assert "fsspec" in result.stdout
    assert "cloud URL" in result.stdout
    assert "--temp-dir" in result.stdout
    assert "--log-file" in result.stdout


def test_workflow_downloads_to_src_then_converts(
    tmp_path, monkeypatch, dashboards
):
    downloads: list[Path] = []
    conversions: list[Path] = []

    def fake_download(_record, destination, on_progress=None):
        downloads.append(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.touch()
        if on_progress:
            on_progress(100, 100)
        return destination

    def fake_convert(_record, output, **_options):
        conversions.append(output)
        output.touch()
        return [("decode", 1.0), ("nearblack", 1.0), ("cog", 1.0)]

    monkeypatch.setattr(cli, "download_zip", fake_download)
    monkeypatch.setattr(cli, "convert", fake_convert)

    failures = cli._run_workflow(
        {2023: [record()]},
        state="OH",
        output_dir=tmp_path,
        no_convert=False,
        keep_zip=False,
        keep_sid=False,
        keep_src=False,
        jpeg_quality=75,
        t_srs=None,
        warp_memory=256,
        gdal_image="klokantech/gdal",
        gdal_cachemax=512,
        workers=1,
        convert_workers=1,
    )

    basename = record().basename
    assert failures == []
    assert downloads == [tmp_path / "2023" / "oh" / "src" / record().filename]
    assert conversions == [tmp_path / "2023" / "oh" / f"{basename}.tif"]
    assert dashboards[0].completed_steps == dashboards[0].total_steps == 4
    assert dashboards[0].stage_state(_record_key(), "download") == "complete"
    assert dashboards[0].stage_state(_record_key(), "decode") == "complete"
    assert dashboards[0].stage_state(_record_key(), "nearblack") == "complete"
    assert dashboards[0].stage_state(_record_key(), "cog") == "complete"


def test_download_only_dashboard_tracks_download_and_extract(
    tmp_path, monkeypatch, dashboards
):
    downloads: list[Path] = []

    def fake_download(_record, destination, on_progress=None):
        downloads.append(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.touch()
        return destination

    def fake_extract(_archive, extract_dir):
        extract_dir.mkdir(parents=True)
        sid = extract_dir / f"{record().basename}.sid"
        sid.touch()
        return sid

    monkeypatch.setattr(cli, "download_zip", fake_download)
    monkeypatch.setattr(cli, "extract_sid", fake_extract)

    failures = cli._run_workflow(
        {2023: [record()]},
        state="OH",
        output_dir=tmp_path,
        no_convert=True,
        keep_zip=False,
        keep_sid=False,
        keep_src=False,
        jpeg_quality=75,
        t_srs=None,
        warp_memory=256,
        gdal_image="klokantech/gdal",
        gdal_cachemax=512,
        workers=1,
        convert_workers=1,
    )

    assert failures == []
    assert downloads == [tmp_path / "2023" / "oh" / record().filename]
    assert dashboards[0].completed_steps == dashboards[0].total_steps == 2
    assert dashboards[0].stage_state(_record_key(), "download") == "complete"
    assert dashboards[0].stage_state(_record_key(), "extract") == "complete"


def test_workflow_log_records_per_file_stage_timings(tmp_path, monkeypatch):
    def fake_download(_record, destination, on_progress=None):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.touch()
        return destination

    def fake_convert(_record, output, **_options):
        output.touch()
        return [("decode", 1.25), ("nearblack", 12.6), ("cog", 64.0)]

    monkeypatch.setattr(cli, "download_zip", fake_download)
    monkeypatch.setattr(cli, "convert", fake_convert)
    log_path = tmp_path / "logs" / "download.log"

    with RunLog(log_path) as run_log:
        failures = cli._run_workflow(
            {2023: [record()]},
            state="OH",
            output_dir=tmp_path / "output",
            no_convert=False,
            keep_zip=False,
            keep_sid=False,
            keep_src=False,
            jpeg_quality=75,
            t_srs=None,
            warp_memory=256,
            gdal_image="klokantech/gdal",
            gdal_cachemax=512,
            workers=1,
            convert_workers=1,
            run_log=run_log,
        )

    logged = log_path.read_text()
    assert failures == []
    assert f'archive="{record().filename}"' in logged
    assert 'stage=download stage_name="Download" status=complete' in logged
    assert 'stage=decode stage_name="MrSID conversion" status=complete' in logged
    assert "duration_seconds=1.250" in logged
    assert 'stage=nearblack stage_name="Nearblack" status=complete' in logged
    assert "duration_seconds=12.600" in logged
    assert 'stage=cog stage_name="Warp" status=complete' in logged
    assert "duration_seconds=64.000" in logged
    assert f'archive="{record().filename}" archive_key=' in logged
    assert "status=complete" in logged


def test_workflow_log_records_failure_stage_and_full_diagnostics(
    tmp_path, monkeypatch, dashboards
):
    def fake_download(_record, destination, on_progress=None):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.touch()
        return destination

    def fake_convert(_record, _output, **options):
        options["on_stage"]("decode", "skipped", None)
        options["on_stage"]("nearblack", "started", None)
        raise ConversionError(
            "nearblack failed (exit 1):\nshort terminal tail",
            command=["docker", "run", "nearblack"],
            stdout="complete stdout diagnostics",
            stderr="complete stderr diagnostics",
        )

    monkeypatch.setattr(cli, "download_zip", fake_download)
    monkeypatch.setattr(cli, "convert", fake_convert)
    log_path = tmp_path / "download.log"

    with RunLog(log_path) as run_log:
        failures = cli._run_workflow(
            {2023: [record()]},
            state="OH",
            output_dir=tmp_path / "output",
            no_convert=False,
            keep_zip=False,
            keep_sid=False,
            keep_src=False,
            jpeg_quality=75,
            t_srs=None,
            warp_memory=256,
            gdal_image="klokantech/gdal",
            gdal_cachemax=512,
            workers=1,
            convert_workers=1,
            run_log=run_log,
        )

    logged = log_path.read_text()
    assert failures == [
        (record().filename, "nearblack failed (exit 1):\nshort terminal tail")
    ]
    assert dashboards[0].stage_state(_record_key(), "nearblack") == "failed"
    assert 'stage=nearblack stage_name="Nearblack"' in logged
    assert "status=failed error_type=ConversionError" in logged
    assert "Traceback (most recent call last)" in logged
    assert 'command="docker run nearblack"' in logged
    assert "complete stdout diagnostics" in logged
    assert "complete stderr diagnostics" in logged


def test_cloud_workflow_uploads_final_cog_and_removes_local_copy(
    tmp_path, monkeypatch, dashboards
):
    store = OutputStore.from_url(f"memory://ez-naip-{uuid4().hex}/naip")
    downloads: list[Path] = []
    retention_options: list[tuple[bool, bool, bool]] = []

    def fake_download(_record, destination, on_progress=None):
        downloads.append(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.touch()
        return destination

    def fake_convert(_record, output, **options):
        retention_options.append(
            (options["keep_zip"], options["keep_sid"], options["keep_src"])
        )
        output.write_bytes(b"complete cog")
        return [("cog", 1.0)]

    monkeypatch.setattr(cli, "download_zip", fake_download)
    monkeypatch.setattr(cli, "convert", fake_convert)

    failures = cli._run_workflow(
        {2023: [record()]},
        state="OH",
        output_dir=tmp_path,
        no_convert=False,
        keep_zip=False,
        keep_sid=False,
        keep_src=False,
        jpeg_quality=75,
        t_srs=None,
        warp_memory=256,
        gdal_image="klokantech/gdal",
        gdal_cachemax=512,
        workers=1,
        convert_workers=1,
        output_store=store,
    )

    relative = f"2023/oh/{record().basename}.tif"
    local_output = tmp_path / relative
    assert failures == []
    assert downloads == [
        tmp_path / "2023" / "oh" / "src" / record().filename
    ]
    assert retention_options == [(True, True, True)]
    assert store.fs.cat(store.path(relative)) == b"complete cog"
    assert not downloads[0].exists()
    assert not local_output.exists()
    assert dashboards[0].completed_steps == dashboards[0].total_steps == 5
    assert dashboards[0].stage_state(_record_key(), "upload") == "complete"


def test_cloud_workflow_skips_existing_remote_cog(
    tmp_path, monkeypatch, dashboards
):
    store = OutputStore.from_url(f"memory://ez-naip-{uuid4().hex}/naip")
    relative = f"2023/oh/{record().basename}.tif"
    store.fs.pipe_file(store.path(relative), b"existing cog")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("completed remote output should be skipped")

    monkeypatch.setattr(cli, "download_zip", unexpected)
    monkeypatch.setattr(cli, "convert", unexpected)

    failures = cli._run_workflow(
        {2023: [record()]},
        state="OH",
        output_dir=tmp_path,
        no_convert=False,
        keep_zip=False,
        keep_sid=False,
        keep_src=False,
        jpeg_quality=75,
        t_srs=None,
        warp_memory=256,
        gdal_image="klokantech/gdal",
        gdal_cachemax=512,
        workers=1,
        convert_workers=1,
        output_store=store,
    )

    assert failures == []
    assert dashboards[0].completed_steps == dashboards[0].total_steps == 5
    for stage in ("download", "decode", "nearblack", "cog", "upload"):
        assert dashboards[0].stage_state(_record_key(), stage) == "skipped"


def test_cloud_workflow_retries_staged_cog_without_redownloading(
    tmp_path, monkeypatch, dashboards
):
    store = OutputStore.from_url(f"memory://ez-naip-{uuid4().hex}/naip")
    relative = f"2023/oh/{record().basename}.tif"
    local_output = tmp_path / relative
    local_output.parent.mkdir(parents=True)
    local_output.write_bytes(b"staged cog")
    conversions: list[Path] = []

    def unexpected_download(*_args, **_kwargs):
        raise AssertionError("a completed local COG should not be redownloaded")

    def fake_convert(_record, output, **_options):
        conversions.append(output)
        assert output.exists()
        return []

    monkeypatch.setattr(cli, "download_zip", unexpected_download)
    monkeypatch.setattr(cli, "convert", fake_convert)

    failures = cli._run_workflow(
        {2023: [record()]},
        state="OH",
        output_dir=tmp_path,
        no_convert=False,
        keep_zip=False,
        keep_sid=False,
        keep_src=False,
        jpeg_quality=75,
        t_srs=None,
        warp_memory=256,
        gdal_image="klokantech/gdal",
        gdal_cachemax=512,
        workers=1,
        convert_workers=1,
        output_store=store,
    )

    assert failures == []
    assert conversions == [local_output]
    assert store.fs.cat(store.path(relative)) == b"staged cog"
    assert not local_output.exists()
    assert dashboards[0].completed_steps == dashboards[0].total_steps == 5
    assert dashboards[0].stage_state(_record_key(), "download") == "skipped"
    assert dashboards[0].stage_state(_record_key(), "upload") == "complete"


def test_cloud_upload_failure_retains_local_cog(
    tmp_path, monkeypatch, dashboards
):
    store = OutputStore.from_url(f"memory://ez-naip-{uuid4().hex}/naip")

    def fake_download(_record, destination, on_progress=None):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.touch()
        return destination

    def fake_convert(_record, output, **_options):
        output.write_bytes(b"complete cog")
        return [("cog", 1.0)]

    def fail_publish(_output, _relative):
        raise StorageError("cloud unavailable")

    monkeypatch.setattr(cli, "download_zip", fake_download)
    monkeypatch.setattr(cli, "convert", fake_convert)
    monkeypatch.setattr(store, "publish", fail_publish)

    failures = cli._run_workflow(
        {2023: [record()]},
        state="OH",
        output_dir=tmp_path,
        no_convert=False,
        keep_zip=False,
        keep_sid=False,
        keep_src=False,
        jpeg_quality=75,
        t_srs=None,
        warp_memory=256,
        gdal_image="klokantech/gdal",
        gdal_cachemax=512,
        workers=1,
        convert_workers=1,
        output_store=store,
    )

    local_output = tmp_path / "2023" / "oh" / f"{record().basename}.tif"
    local_archive = tmp_path / "2023" / "oh" / "src" / record().filename
    assert failures == [(record().filename, "cloud unavailable")]
    assert local_output.read_bytes() == b"complete cog"
    assert local_archive.exists()
    assert dashboards[0].completed_steps == 4
    assert dashboards[0].total_steps == 5
    assert dashboards[0].stage_state(_record_key(), "upload") == "failed"


@pytest.mark.parametrize("keep_option", ["zip", "sid", "src"])
def test_cloud_output_rejects_keep_options(keep_option):
    store = OutputStore.from_url(f"memory://ez-naip-{uuid4().hex}/naip")

    with pytest.raises(typer.BadParameter, match="cannot be used with cloud output"):
        cli._validate_output_options(
            store,
            no_convert=False,
            keep_zip=keep_option == "zip",
            keep_sid=keep_option == "sid",
            keep_src=keep_option == "src",
        )


def test_cloud_output_rejects_no_convert():
    store = OutputStore.from_url(f"memory://ez-naip-{uuid4().hex}/naip")

    with pytest.raises(typer.BadParameter, match="requires a local output directory"):
        cli._validate_output_options(
            store,
            no_convert=True,
            keep_zip=False,
            keep_sid=False,
            keep_src=False,
        )


def test_cli_reports_invalid_cloud_option_combination(monkeypatch):
    def unexpected_resolution(*_args):
        raise AssertionError("invalid output options should fail before Box access")

    monkeypatch.setattr(cli, "_resolve_records", unexpected_resolution)

    result = runner.invoke(
        cli.app,
        [
            "download",
            "--state",
            "OH",
            "--output",
            f"memory://ez-naip-{uuid4().hex}/naip",
            "--keep-src",
        ],
    )

    assert result.exit_code == 2
    assert "--keep-src cannot be used with cloud" in result.stderr
    assert "only final COGs are uploaded" in result.stderr


def test_cli_logs_validation_errors(tmp_path):
    log_path = tmp_path / "download.log"

    result = runner.invoke(
        cli.app,
        [
            "download",
            "--state",
            "invalid",
            "--log-file",
            str(log_path),
        ],
    )

    logged = log_path.read_text()
    assert result.exit_code == 2
    assert "run status=failed exit_code=2" in logged
    assert "error_type=BadParameter" in logged
    assert "Unknown state: INVALID" in logged


def test_dry_run_does_not_initialize_output_backend(monkeypatch):
    monkeypatch.setattr(
        cli,
        "_resolve_records",
        lambda _client, _state, _years, _product: [record()],
    )

    def unexpected_output(_url):
        raise AssertionError("dry runs do not access the output backend")

    monkeypatch.setattr(cli.OutputStore, "from_url", unexpected_output)

    result = runner.invoke(
        cli.app,
        [
            "download",
            "--state",
            "OH",
            "--output",
            "missing-backend://bucket/naip",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    assert "1 matching NAIP dataset" in result.stdout
    assert "Total download size: 100 B" in result.stdout


def test_cli_preserves_local_output_workflow(tmp_path, monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(
        cli,
        "_resolve_records",
        lambda _client, _state, _years, _product: [record()],
    )
    monkeypatch.setattr(cli, "preflight", lambda _image: None)

    def fake_workflow(_records, **options):
        captured.update(options)
        return []

    monkeypatch.setattr(cli, "_run_workflow", fake_workflow)

    result = runner.invoke(
        cli.app,
        ["download", "--state", "OH", "--output", str(tmp_path)],
    )

    assert result.exit_code == 0
    assert captured["output_dir"] == tmp_path
    assert captured["output_store"].is_local
    assert "Done: 1 year(s) of OH" in result.stdout


def test_cli_writes_requested_log_file(tmp_path, monkeypatch):
    captured: dict = {}
    log_path = tmp_path / "logs" / "download.log"
    monkeypatch.setattr(
        cli,
        "_resolve_records",
        lambda _client, _state, _years, _product: [record()],
    )
    monkeypatch.setattr(cli, "preflight", lambda _image: None)

    def fake_workflow(_records, **options):
        captured.update(options)
        return []

    monkeypatch.setattr(cli, "_run_workflow", fake_workflow)

    result = runner.invoke(
        cli.app,
        [
            "download",
            "--state",
            "OH",
            "--output",
            str(tmp_path / "output"),
            "--log-file",
            str(log_path),
        ],
    )

    logged = log_path.read_text()
    assert result.exit_code == 0
    assert captured["run_log"].path == log_path
    assert "Writing detailed log to" in result.stdout
    assert str(log_path) in result.stdout.replace("\n", "")
    assert "run status=started" in logged
    assert 'state="OH"' in logged
    assert "selection status=complete archives=1 years=1" in logged
    assert "workflow status=complete archives=1 years=1" in logged
    assert "run status=complete" in logged


def test_cli_removes_cloud_staging_after_success(tmp_path, monkeypatch):
    captured: dict = {}
    destination = f"memory://ez-naip-{uuid4().hex}/naip"
    monkeypatch.setattr(
        cli,
        "_resolve_records",
        lambda _client, _state, _years, _product: [record()],
    )
    monkeypatch.setattr(cli, "preflight", lambda _image: None)

    def fake_workflow(_records, **options):
        captured.update(options)
        artifact = options["output_dir"] / "2023" / "oh" / "image.tif"
        artifact.parent.mkdir(parents=True)
        artifact.touch()
        return []

    monkeypatch.setattr(cli, "_run_workflow", fake_workflow)

    result = runner.invoke(
        cli.app,
        [
            "download",
            "--state",
            "OH",
            "--output",
            destination,
            "--temp-dir",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 0
    assert captured["output_store"].is_remote
    assert not captured["output_dir"].exists()
    assert "Done: 1 year(s) of OH" in result.stdout


def test_successful_cloud_run_removes_private_staging_tree(tmp_path):
    staging = tmp_path / "ez-naip" / "oh-1234"
    artifact = staging / "2023" / "oh" / "image.tif"
    artifact.parent.mkdir(parents=True)
    artifact.touch()

    cli._remove_staging_tree(staging)

    assert not staging.exists()
    assert not staging.parent.exists()
