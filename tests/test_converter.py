"""Docker command construction and resume behavior for the GDAL pipeline."""

import zipfile
from pathlib import Path
from threading import Event, Thread

import pytest

from ez_naip import converter
from ez_naip.catalog import CcmRecord


def record(rgb_from_m: bool = False, product: str = "m") -> CcmRecord:
    return CcmRecord(
        state="OH",
        year=2023,
        county_fips="39145",
        product=product,
        filename="ortho_1-1_hm_s_oh145_2023_1.zip",
        size_bytes=100,
        updated=None,
        box_file_id="1",
        download_url="https://example.com/1",
        rgb_from_m=rgb_from_m,
    )


@pytest.fixture
def output(tmp_path):
    return tmp_path / "ortho_1-1_hm_s_oh145_2023_1.tif"


@pytest.fixture
def paths(output):
    result = converter.conversion_paths(record(), output)
    result.archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(result.archive, "w") as archive:
        archive.writestr(f"{record().basename}.sid", b"not a real sid")
    return result


@pytest.fixture
def run_calls(tmp_path, monkeypatch):
    """Record commands and create the output that mocked GDAL would write."""
    calls: list[list[str]] = []

    def fake_run(command, _what):
        calls.append(command)
        tool = tool_of(command)
        if tool == "nearblack":
            container_output = command[command.index("-o") + 1]
        else:
            container_output = command[-1]
        output_path = tmp_path / container_output.removeprefix("/data/")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.touch()
        return ""

    monkeypatch.setattr(converter, "_run", fake_run)
    return calls


def image_of(command: list[str]) -> str:
    return next(
        value
        for value in command
        if value in (converter.DEFAULT_GDAL_IMAGE, converter.MODERN_GDAL_IMAGE)
    )


def tool_of(command: list[str]) -> str:
    image = image_of(command)
    return command[command.index(image) + 1]


def test_conversion_paths_are_isolated_under_src(output):
    paths = converter.conversion_paths(record(), output)
    assert paths.archive == output.parent / "src" / record().filename
    assert paths.decoded.name.endswith(".decoded.tif")
    assert paths.masked.name.endswith(".nearblack.tif")
    assert paths.output == output


def test_decode_uses_mrsid_image_and_jpeg_intermediate(paths, run_calls):
    converter.decode_mrsid(record(), paths)

    assert [tool_of(command) for command in run_calls] == ["gdal_translate"]
    command = run_calls[0]
    assert image_of(command) == converter.DEFAULT_GDAL_IMAGE
    assert command[command.index("-of") + 1] == "GTiff"
    assert "COMPRESS=JPEG" in command
    assert "JPEG_QUALITY=75" in command
    assert "PHOTOMETRIC=YCBCR" not in command
    assert "PREDICTOR=2" not in command
    assert "-b" not in command
    assert paths.decoded.exists()
    assert not list(paths.decoded.parent.glob("*.part"))


@pytest.mark.parametrize(
    ("product", "rgb_from_m"),
    [("n", False), ("c", False), ("m", True)],
)
def test_decode_uses_ycbcr_for_three_band_color_intermediates(
    paths, run_calls, product, rgb_from_m
):
    converter.decode_mrsid(
        record(product=product, rgb_from_m=rgb_from_m),
        paths,
        jpeg_quality=82,
    )

    command = run_calls[0]
    assert "COMPRESS=JPEG" in command
    assert "JPEG_QUALITY=82" in command
    assert "PHOTOMETRIC=YCBCR" in command
    assert "INTERLEAVE=PIXEL" in command


def test_decode_selects_rgb_bands_for_natural_color_fallback(
    output, tmp_path, run_calls
):
    fallback = record(rgb_from_m=True)
    paths = converter.conversion_paths(fallback, output)
    paths.archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(paths.archive, "w") as archive:
        archive.writestr(f"{fallback.basename}.sid", b"sid")

    converter.decode_mrsid(fallback, paths)

    command = run_calls[0]
    assert command.count("-b") == 3
    assert [
        command[index + 1] for index, value in enumerate(command) if value == "-b"
    ] == [
        "1",
        "2",
        "3",
    ]
    assert "PHOTOMETRIC=YCBCR" in command


def test_nearblack_sets_mask_and_ycbcr_jpeg_compression(paths, run_calls):
    paths.decoded.touch()

    converter.mask_nearblack(
        paths,
        jpeg_quality=60,
        cachemax=512,
        ycbcr=True,
    )

    assert [tool_of(command) for command in run_calls] == ["nearblack"]
    command = run_calls[0]
    assert image_of(command) == converter.MODERN_GDAL_IMAGE
    assert "-setmask" in command
    assert "COMPRESS=JPEG" in command
    assert "JPEG_QUALITY=60" in command
    assert "PHOTOMETRIC=YCBCR" in command
    assert "INTERLEAVE=PIXEL" in command
    assert command[command.index("GDAL_CACHEMAX") + 1] == "512"
    assert command[-1].endswith(paths.decoded.name)
    assert paths.masked.exists()


def test_nearblack_omits_ycbcr_for_four_band_intermediate(paths, run_calls):
    paths.decoded.touch()

    converter.mask_nearblack(paths)

    command = run_calls[0]
    assert "COMPRESS=JPEG" in command
    assert "PHOTOMETRIC=YCBCR" not in command


def test_warp_creates_jpeg_cog_without_reprojection(paths, run_calls):
    paths.masked.touch()

    converter.warp_cog(paths, jpeg_quality=65, warp_memory=256)

    assert [tool_of(command) for command in run_calls] == ["gdalwarp"]
    command = run_calls[0]
    assert image_of(command) == converter.MODERN_GDAL_IMAGE
    assert command[command.index("-of") + 1] == "COG"
    assert "COMPRESS=JPEG" in command
    assert "QUALITY=65" in command
    assert command[command.index("-wm") + 1] == "256"
    assert "-t_srs" not in command
    assert "-cutline" not in command and "-crop_to_cutline" not in command
    assert "-dstalpha" in command
    assert paths.output.exists()


def test_warp_optionally_reprojects(paths, run_calls):
    paths.masked.touch()

    converter.warp_cog(paths, t_srs="EPSG:5070")

    command = run_calls[0]
    assert command[command.index("-t_srs") + 1] == "EPSG:5070"


def test_convert_runs_three_stages_and_cleans_intermediates(output, paths, run_calls):
    events: list[tuple[str, str, float | None]] = []

    timings = converter.convert(
        record(),
        output,
        on_stage=lambda stage, event, seconds: events.append(
            (stage, event, seconds)
        ),
    )

    assert [tool_of(command) for command in run_calls] == [
        "gdal_translate",
        "nearblack",
        "gdalwarp",
    ]
    assert [stage for stage, _seconds in timings] == ["decode", "nearblack", "cog"]
    assert output.exists()
    assert not paths.archive.exists()
    assert not paths.extract_dir.exists()
    assert not paths.decoded.exists()
    assert not paths.masked.exists()
    assert not output.with_name(f"{output.name}.part").exists()
    assert [(stage, event) for stage, event, _seconds in events] == [
        ("decode", "started"),
        ("decode", "completed"),
        ("nearblack", "started"),
        ("nearblack", "completed"),
        ("cog", "started"),
        ("cog", "completed"),
    ]
    assert all(
        seconds is not None
        for _stage, event, seconds in events
        if event == "completed"
    )


def test_convert_uses_ycbcr_for_both_three_band_intermediates(
    output, paths, run_calls
):
    converter.convert(record(product="n"), output)

    translate, nearblack, _warp = run_calls
    assert "PHOTOMETRIC=YCBCR" in translate
    assert "PHOTOMETRIC=YCBCR" in nearblack


def test_convert_keep_flags_preserve_sources(output, paths, run_calls):
    converter.convert(record(), output, keep_zip=True, keep_sid=True, keep_src=True)

    assert paths.archive.exists()
    assert paths.extract_dir.exists()
    assert paths.decoded.exists()
    assert paths.masked.exists()


def test_cleanup_conversion_removes_retained_pipeline_and_output(
    output, paths, run_calls
):
    converter.convert(record(), output, keep_zip=True, keep_sid=True, keep_src=True)
    Path(f"{output}.aux.xml").touch()

    converter.cleanup_conversion(paths, remove_output=True)

    assert not paths.archive.exists()
    assert not paths.extract_dir.exists()
    assert not paths.decoded.exists()
    assert not paths.masked.exists()
    assert not paths.output.exists()
    assert not Path(f"{output}.aux.xml").exists()


def test_convert_resumes_from_nearblack_output(output, paths, run_calls):
    paths.archive.unlink()
    paths.masked.touch()
    events: list[tuple[str, str]] = []

    timings = converter.convert(
        record(),
        output,
        on_stage=lambda stage, event, _seconds: events.append((stage, event)),
    )

    assert [tool_of(command) for command in run_calls] == ["gdalwarp"]
    assert [stage for stage, _seconds in timings] == ["cog"]
    assert events == [
        ("decode", "skipped"),
        ("nearblack", "skipped"),
        ("cog", "started"),
        ("cog", "completed"),
    ]


def test_convert_reports_all_stages_skipped_for_existing_output(output):
    output.touch()
    events: list[tuple[str, str]] = []

    timings = converter.convert(
        record(),
        output,
        on_stage=lambda stage, event, _seconds: events.append((stage, event)),
    )

    assert timings == []
    assert events == [
        ("decode", "skipped"),
        ("nearblack", "skipped"),
        ("cog", "skipped"),
    ]


def test_extract_sid_resumes_without_archive(paths):
    sid_path = converter.extract_sid(paths.archive, paths.extract_dir)
    paths.archive.unlink()

    assert converter.extract_sid(paths.archive, paths.extract_dir) == sid_path
    assert sid_path.exists()
    assert not paths.extract_dir.with_name(f"{paths.extract_dir.name}.part").exists()


def test_extract_sid_rejects_bad_or_empty_archives(tmp_path):
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(converter.ConversionError, match="not a valid zip"):
        converter.extract_sid(bad, tmp_path / "bad")

    empty = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty, "w"):
        pass
    with pytest.raises(converter.ConversionError, match="No .sid"):
        converter.extract_sid(empty, tmp_path / "empty")


def test_failed_process_preserves_full_diagnostics_for_logging(monkeypatch):
    stderr = "early diagnostic\n" + "x" * 2500 + "\nfinal diagnostic"

    class FailedProcess:
        returncode = 2
        stdout = "full stdout"

    FailedProcess.stderr = stderr
    monkeypatch.setattr(
        converter.subprocess,
        "run",
        lambda *_args, **_kwargs: FailedProcess(),
    )
    command = ["docker", "run", "nearblack"]

    with pytest.raises(converter.ConversionError) as caught:
        converter._run(command, "nearblack image.tif")

    assert caught.value.command == tuple(command)
    assert caught.value.stdout == "full stdout"
    assert caught.value.stderr == stderr
    assert "final diagnostic" in str(caught.value)
    assert "early diagnostic" not in str(caught.value)


def test_docker_command_has_invocation_label(tmp_path):
    docker_run = converter.DockerRun("test-run")

    command = converter._docker(
        tmp_path,
        converter.MODERN_GDAL_IMAGE,
        ["gdalinfo", "/data/input.tif"],
        docker_run=docker_run,
    )

    label_index = command.index("--label")
    assert command[label_index + 1] == "org.eznaip.run_id=test-run"


def test_docker_run_force_removes_only_labeled_containers(monkeypatch):
    docker_run = converter.DockerRun("test-run")
    containers = ["container-one", "container-two"]
    calls: list[list[str]] = []

    class CompletedProcess:
        returncode = 0

        def communicate(self):
            return "", ""

    monkeypatch.setattr(
        converter.subprocess,
        "Popen",
        lambda *_args, **_kwargs: CompletedProcess(),
    )

    def fake_run(command, **_kwargs):
        calls.append(command)
        if command[:2] == ["docker", "ps"]:
            return converter.subprocess.CompletedProcess(
                command,
                0,
                stdout="\n".join(containers),
                stderr="",
            )
        assert command == ["docker", "rm", "--force", *containers]
        containers.clear()
        return converter.subprocess.CompletedProcess(
            command,
            0,
            stdout="",
            stderr="",
        )

    monkeypatch.setattr(converter.subprocess, "run", fake_run)
    docker_run.run(["docker", "run", "image"], "test container")

    assert docker_run.terminate() is None
    ps_calls = [command for command in calls if command[:2] == ["docker", "ps"]]
    assert ps_calls
    assert all(
        command[-2:] == ["--filter", "label=org.eznaip.run_id=test-run"]
        for command in ps_calls
    )
    assert ["docker", "rm", "--force", "container-one", "container-two"] in calls


def test_docker_run_termination_unblocks_active_container(monkeypatch):
    docker_run = converter.DockerRun("test-run")
    started = Event()
    stopped = Event()
    errors: list[BaseException] = []

    class RunningProcess:
        returncode = None

        def communicate(self):
            started.set()
            assert stopped.wait(timeout=2)
            return "partial output", "terminated"

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15
            stopped.set()

        def wait(self, timeout=None):
            assert stopped.wait(timeout=timeout)
            return self.returncode

    process = RunningProcess()
    monkeypatch.setattr(
        converter.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    monkeypatch.setattr(
        converter.subprocess,
        "run",
        lambda command, **_kwargs: converter.subprocess.CompletedProcess(
            command,
            0,
            stdout="",
            stderr="",
        ),
    )

    def run_container():
        try:
            docker_run.run(["docker", "run", "image"], "test container")
        except BaseException as exc:
            errors.append(exc)

    worker = Thread(target=run_container)
    worker.start()
    assert started.wait(timeout=2)

    assert docker_run.terminate() is None
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], converter.ConversionError)
    assert "exit -15" in str(errors[0])
    with pytest.raises(converter.ConversionError, match="ez-naip is stopping"):
        docker_run.run(["docker", "run", "another-image"], "another container")
