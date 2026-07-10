"""Resolver logic against a fake Box client (no network)."""

from ez_naip.box_client import ROOT_FOLDER_ID, BoxItem
from ez_naip.resolver import resolve


def folder(id_: str, name: str) -> BoxItem:
    return BoxItem(type="folder", id=id_, name=name, size=None, updated=None)


def file_(id_: str, name: str, size: int = 100) -> BoxItem:
    return BoxItem(type="file", id=id_, name=name, size=size, updated=None)


class FakeClient:
    """2023/OH has _m + _n subfolders; 2016/RI has direct files."""

    def __init__(self):
        self.tree = {
            str(ROOT_FOLDER_ID): [
                folder("ref", "1-NAIP Reference Files"),
                folder("y2023", "2023"),
                folder("y2016", "2016"),
            ],
            "y2023": [folder("oh", "OH"), folder("wv", "WV")],
            "y2016": [folder("ri", "ri")],
            "oh": [folder("oh_m", "oh_m"), folder("oh_n", "oh_n")],
            "wv": [folder("wv_n", "wv_n")],
            "oh_m": [
                file_("1", "ortho_1-1_hm_s_oh145_2023_1.zip"),
                file_("2", "ortho_1-1_hm_s_oh105_2023_1.zip"),
            ],
            "oh_n": [file_("3", "ortho_1-1_hn_s_oh145_2023_1.zip")],
            "wv_n": [file_("4", "ortho_1-1_hn_s_wv001_2023_1.zip")],
            "ri": [
                file_("5", "ortho_1-1_hn_s_ri009_2016_1.zip"),
                file_("6", "some_readme.pdf"),
            ],
        }

    def list_folder(self, folder_id):
        return self.tree[str(folder_id)]


def test_m_supersedes_n_by_default():
    records = resolve(FakeClient(), state="OH", years=[2023])
    assert {r.filename for r in records} == {
        "ortho_1-1_hm_s_oh145_2023_1.zip",
        "ortho_1-1_hm_s_oh105_2023_1.zip",
    }


def test_explicit_product_overrides_preference():
    records = resolve(FakeClient(), state="OH", years=[2023], product="n")
    # oh145 has a real n product; oh105 only has m, so it falls back to the
    # 4-band file flagged for RGB extraction.
    by_name = {r.filename: r for r in records}
    assert set(by_name) == {
        "ortho_1-1_hn_s_oh145_2023_1.zip",
        "ortho_1-1_hm_s_oh105_2023_1.zip",
    }
    assert not by_name["ortho_1-1_hn_s_oh145_2023_1.zip"].rgb_from_m
    assert by_name["ortho_1-1_hm_s_oh105_2023_1.zip"].rgb_from_m


def test_explicit_c_product_has_no_fallback():
    records = resolve(FakeClient(), state="OH", years=[2023], product="c")
    assert records == []


def test_direct_files_and_case_insensitive_state():
    records = resolve(FakeClient(), state="ri")
    assert len(records) == 1
    assert records[0].year == 2016
    assert records[0].county_fips == "44009"


def test_only_requested_state_is_crawled():
    records = resolve(FakeClient(), state="WV", years=[2023])
    assert {record.state for record in records} == {"WV"}


def test_missing_year_is_empty():
    records = resolve(FakeClient(), state="OH", years=[1999])
    assert records == []
