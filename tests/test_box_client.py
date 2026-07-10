from pathlib import Path

import pytest

from ez_naip.box_client import BoxPageFormatError, _item_from_raw, parse_stream_data

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_real_root_page():
    html = (FIXTURES / "root.html").read_text()
    payload = parse_stream_data(html)
    assert payload["pageCount"] == 2
    items = payload["items"]
    assert len(items) == 20
    names = {item["name"] for item in items}
    assert "2023" in names
    assert "1-NAIP Reference Files" in names


def test_item_from_raw_folder_and_file():
    html = (FIXTURES / "root.html").read_text()
    payload = parse_stream_data(html)
    items = [_item_from_raw(raw) for raw in payload["items"]]
    folders = [i for i in items if i.is_folder]
    assert folders and all(i.size is None for i in folders)
    assert all(isinstance(i.id, str) for i in items)


def test_parse_garbage_raises():
    with pytest.raises(BoxPageFormatError):
        parse_stream_data("<html><body>nothing here</body></html>")


def test_parse_bad_payload_raises():
    html = '<script>Box.postStreamData = {"other-key": 1};</script>'
    with pytest.raises(BoxPageFormatError):
        parse_stream_data(html)
