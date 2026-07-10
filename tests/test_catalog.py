from ez_naip.box_client import BoxItem
from ez_naip.catalog import parse_ccm_filename, parse_product_folder


def _file(name: str, size: int | None = 123) -> BoxItem:
    return BoxItem(
        type="file", id="42", name=name, size=size, updated="2024-03-14T00:00:00+00:00"
    )


def test_modern_ccm_filename():
    rec = parse_ccm_filename(_file("ortho_1-1_hm_s_oh145_2023_1.zip"), state_hint="OH")
    assert rec is not None
    assert rec.state == "OH"
    assert rec.year == 2023
    assert rec.county_fips == "39145"
    assert rec.product == "m"
    assert rec.basename == "ortho_1-1_hm_s_oh145_2023_1"
    assert "file_id=f_42" in rec.download_url


def test_older_ccm_filename_variants():
    rec = parse_ccm_filename(_file("ortho_1-1_hn_s_ri009_2016_1.zip"), state_hint="RI")
    assert rec is not None and rec.product == "n" and rec.county_fips == "44009"

    rec = parse_ccm_filename(_file("ortho_1-1_1n_s_ks001_2010_1.zip"), state_hint="KS")
    assert rec is not None and rec.product == "n" and rec.year == 2010


def test_product_hint_wins_over_filename():
    rec = parse_ccm_filename(
        _file("ortho_1-1_hn_s_oh145_2023_1.zip"), state_hint="OH", product_hint="c"
    )
    assert rec is not None and rec.product == "c"


def test_non_ccm_files_are_skipped():
    assert parse_ccm_filename(_file("readme.pdf"), state_hint="OH") is None
    assert parse_ccm_filename(_file("NAIP CCM FAQ 2025.pdf"), state_hint="OH") is None
    assert parse_ccm_filename(_file("something_else.zip"), state_hint="OH") is None


def test_product_folder_names():
    assert parse_product_folder("oh_m") == "m"
    assert parse_product_folder("RI_N") == "n"
    assert parse_product_folder("wv_c") == "c"
    assert parse_product_folder("oh") is None
    assert parse_product_folder("oh_x") is None
