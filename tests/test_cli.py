from pathlib import Path

from typer.testing import CliRunner

from ez_naip import cli
from ez_naip.catalog import CcmRecord

runner = CliRunner()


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


def test_root_exposes_only_download_command():
    result = runner.invoke(cli.app, ["--help"])

    assert result.exit_code == 0
    assert "download" in result.stdout
    assert "index" not in result.stdout


def test_download_does_not_expose_removed_legacy_options():
    result = runner.invoke(cli.app, ["download", "--help"])

    assert result.exit_code == 0
    for option in ("--compression", "--buffer", "--county-file", "--cog"):
        assert option not in result.stdout


def test_workflow_downloads_to_src_then_converts(tmp_path, monkeypatch):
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
