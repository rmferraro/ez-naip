from uuid import uuid4

import pytest

from ez_naip.storage import OutputStore, StorageError


@pytest.fixture
def remote_store():
    store = OutputStore.from_url(f"memory://ez-naip-{uuid4().hex}/outputs")
    yield store
    if store.fs.exists(store.root):
        store.fs.rm(store.root, recursive=True)


def test_local_output_store_preserves_local_paths(tmp_path):
    store = OutputStore.from_url(tmp_path)

    assert store.is_local
    assert not store.is_remote
    assert store.local_path == tmp_path
    assert store.path("2023/oh/image.tif") == str(
        tmp_path / "2023" / "oh" / "image.tif"
    )


def test_output_store_rejects_paths_outside_root(remote_store):
    with pytest.raises(StorageError, match="must be relative"):
        remote_store.path("../image.tif")


def test_remote_staging_path_is_stable_and_destination_specific(tmp_path):
    first = OutputStore.from_url("memory://bucket/first")
    same = OutputStore.from_url("memory://bucket/first")
    other = OutputStore.from_url("memory://bucket/other")

    first_path = first.staging_path(tmp_path, "OH")

    assert first_path == same.staging_path(tmp_path, "OH")
    assert first_path != other.staging_path(tmp_path, "OH")
    assert first_path != first.staging_path(tmp_path, "OH", "2023/image.tif")
    assert first_path.parent == tmp_path / "ez-naip"
    assert first_path.name.startswith("oh-")


def test_publish_promotes_verified_temporary_object(tmp_path, remote_store):
    source = tmp_path / "image.tif"
    source.write_bytes(b"complete cog")
    relative = "2023/oh/image.tif"

    elapsed = remote_store.publish(source, relative)

    assert elapsed >= 0
    assert source.exists()
    assert remote_store.exists(relative)
    assert remote_store.fs.cat(remote_store.path(relative)) == b"complete cog"
    assert not [
        path
        for path in remote_store.fs.find(remote_store.root)
        if ".part-" in path
    ]


def test_publish_failure_removes_remote_part_and_keeps_local(
    tmp_path, remote_store, monkeypatch
):
    source = tmp_path / "image.tif"
    source.write_bytes(b"complete cog")

    def fail_move(_source, _destination):
        raise OSError("promotion unavailable")

    monkeypatch.setattr(remote_store.fs, "mv", fail_move)

    with pytest.raises(StorageError, match="promotion unavailable"):
        remote_store.publish(source, "2023/oh/image.tif")

    assert source.exists()
    assert not remote_store.exists("2023/oh/image.tif")
    assert not [
        path
        for path in remote_store.fs.find(remote_store.root)
        if ".part-" in path
    ]


def test_publish_reconciles_promotion_that_completed_before_error(
    tmp_path, remote_store, monkeypatch
):
    source = tmp_path / "image.tif"
    source.write_bytes(b"complete cog")
    relative = "2023/oh/image.tif"
    original_move = remote_store.fs.mv

    def move_then_fail(temporary, target):
        original_move(temporary, target)
        raise OSError("response lost after promotion")

    monkeypatch.setattr(remote_store.fs, "mv", move_then_fail)

    remote_store.publish(source, relative)

    assert remote_store.fs.cat(remote_store.path(relative)) == b"complete cog"
    assert source.exists()


def test_interrupted_publish_removes_remote_part_and_keeps_local(
    tmp_path, remote_store, monkeypatch
):
    source = tmp_path / "image.tif"
    source.write_bytes(b"complete cog")
    original_put = remote_store.fs.put_file

    def interrupt_after_put(local_path, remote_path):
        original_put(local_path, remote_path)
        raise KeyboardInterrupt

    monkeypatch.setattr(remote_store.fs, "put_file", interrupt_after_put)

    with pytest.raises(KeyboardInterrupt):
        remote_store.publish(source, "2023/oh/image.tif")

    assert source.exists()
    assert not [
        path
        for path in remote_store.fs.find(remote_store.root)
        if ".part-" in path
    ]


def test_publish_rejects_wrong_uploaded_size(tmp_path, remote_store, monkeypatch):
    source = tmp_path / "image.tif"
    source.write_bytes(b"complete cog")
    original_size = remote_store.fs.size

    def wrong_part_size(path):
        size = original_size(path)
        return size + 1 if ".part-" in path else size

    monkeypatch.setattr(remote_store.fs, "size", wrong_part_size)

    with pytest.raises(StorageError, match="Size mismatch"):
        remote_store.publish(source, "2023/oh/image.tif")

    assert source.exists()
    assert not remote_store.exists("2023/oh/image.tif")


def test_publish_does_not_replace_different_existing_object(
    tmp_path, remote_store
):
    source = tmp_path / "image.tif"
    source.write_bytes(b"new complete cog")
    relative = "2023/oh/image.tif"
    remote_store.fs.pipe_file(remote_store.path(relative), b"existing")

    with pytest.raises(StorageError, match="Size mismatch"):
        remote_store.publish(source, relative)

    assert remote_store.fs.cat(remote_store.path(relative)) == b"existing"
    assert source.exists()
