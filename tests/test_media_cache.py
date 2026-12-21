"""Disk cache tests run only in disposable directories, without network access."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import media_cache
from app.media_cache import MediaCache


FIRST, SECOND, THIRD = ("a" * 64, "b" * 64, "c" * 64)


def cache(root, *, ttl=600, quota=4096, reserve=0):
    return MediaCache(root, ttl_seconds=ttl, max_bytes=quota, reserve_bytes=reserve)


def entry(root, key):
    path, = root.glob(f"*-{key}.bin")
    return path


def age(path, seconds):
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def test_restart_and_ttl_do_not_depend_on_reads_or_directory_listing(tmp_path, monkeypatch):
    root = tmp_path / "media"
    assert cache(root).get(FIRST) is None
    assert not root.exists()
    assert cache(root).put(FIRST, b"photo")
    file = entry(root, FIRST)
    age(file, 300)
    written = file.stat().st_mtime_ns
    with monkeypatch.context() as patch:
        def unexpected_scan(*args):
            pytest.fail("A hit or miss must not scan the cache")
        patch.setattr(Path, "iterdir", unexpected_scan)
        assert cache(root).get(FIRST) == b"photo"
        assert cache(root).get(SECOND) is None
    assert file.stat().st_mtime_ns == written
    assert cache(root, ttl=299).get(FIRST) is None
    assert not file.exists()


def test_pruning_quota_and_replacement_preserve_unrelated_files(tmp_path):
    first = cache(tmp_path)
    assert first.put(FIRST, b"x" * 64)
    size = entry(tmp_path, FIRST).stat().st_size
    store = cache(tmp_path, quota=2 * size)
    other = tmp_path / "unrelated.bin"
    other.write_bytes(b"keep this")
    another = tmp_path / f"{FIRST}.bin"
    another.write_bytes(b"keep this too")
    assert store.put(SECOND, b"b" * 64)
    assert store.put(SECOND, b"d" * 64)
    age(entry(tmp_path, FIRST), 60)
    assert store.get(FIRST) == b"x" * 64
    assert store.put(THIRD, b"c" * 64)
    assert store.get(FIRST) is None
    assert store.get(SECOND) == b"d" * 64
    assert store.get(THIRD) == b"c" * 64
    age(entry(tmp_path, SECOND), 601)
    unrelated_partial = tmp_path / ".wbcrm-media-v1-document.part"
    unrelated_partial.write_bytes(b"untouched")
    partial = tmp_path / f".wbcrm-media-v1-{FIRST}-abcd1234.part"
    partial.write_bytes(b"interrupted")
    store.prune()
    assert not partial.exists()
    assert store.get(SECOND) is None
    assert store.get(THIRD) == b"c" * 64
    cache(tmp_path, quota=0).prune()
    assert set(tmp_path.iterdir()) == {other, another, unrelated_partial}


def test_corruption_and_swapped_cabinets_fail_closed(tmp_path):
    store = cache(tmp_path)
    assert store.put(FIRST, b"first")
    assert store.put(SECOND, b"other")
    one = entry(tmp_path, FIRST)
    two = entry(tmp_path, SECOND)
    two.write_bytes(one.read_bytes())
    assert store.get(SECOND) is None
    one.write_bytes(one.read_bytes()[:-1] + b"?")
    assert store.get(FIRST) is None
    assert not one.exists() and not two.exists()


@pytest.mark.parametrize("key", ["../", "A" * 64, FIRST + "\n", "a" * 63, "a" * 65, None])
def test_rejects_bad_keys(tmp_path, key):
    with pytest.raises(ValueError):
        cache(tmp_path).get(key)
    with pytest.raises(ValueError):
        cache(tmp_path).put(key, b"image")
    assert not list(tmp_path.iterdir())


def test_disk_pressure_and_failed_publication_preserve_existing_copy(tmp_path, monkeypatch):
    store = cache(tmp_path, reserve=100)
    assert store.put(FIRST, b"original")
    assert not store.put(FIRST, b"")
    assert not store.put(FIRST, b"x" * 5000)
    assert not cache(tmp_path, ttl=0).put(FIRST, b"x")
    with monkeypatch.context() as patch:
        # First request runs out of room before writing. The second encounters
        # an unrelated disk allocation while flushing the temporary copy.
        free = iter([101, 10000, 99])
        patch.setattr(media_cache.shutil, "disk_usage", lambda path: SimpleNamespace(free=next(free)))
        assert not store.put(FIRST, b"new")
        assert not store.put(FIRST, b"new")
    def fail_replace(*args):
        raise OSError("disk unavailable")
    monkeypatch.setattr(media_cache.os, "replace", fail_replace)
    assert not store.put(FIRST, b"new")
    assert store.get(FIRST) == b"original"
    assert list(tmp_path.iterdir()) == [entry(tmp_path, FIRST)]
    unusable = cache(entry(tmp_path, FIRST))
    assert not unusable.put(SECOND, b"other")
    assert unusable.get(SECOND) is None
    unusable.prune()


def test_concurrent_workers_see_only_whole_entries(tmp_path):
    store = cache(tmp_path)
    assert store.put(FIRST, b"initial")
    samples = [bytes([i]) * 1000 for i in range(12)]

    def worker(value):
        sibling = cache(tmp_path)
        assert sibling.put(FIRST, value)
        sibling.prune()
        return store.get(FIRST)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(data in samples for data in pool.map(worker, samples))
    assert len(list(tmp_path.iterdir())) == 1


def test_hard_links_cannot_read_replace_or_delete_other_content(tmp_path, monkeypatch):
    store = cache(tmp_path)
    assert store.put(FIRST, b"other")
    original = entry(tmp_path, FIRST)
    sibling = tmp_path / "outside.bin"
    before = original.read_bytes()
    try:
        os.link(original, sibling)
    except PermissionError:
        # Restricted Windows environments deny creating even a test link.
        # Exercise the same inode check using its reported link count.
        info = original.lstat()
        original_stat = Path.lstat

        def linked_stat(path):
            if path == original:
                return SimpleNamespace(st_nlink=2, st_mode=info.st_mode)
            return original_stat(path)

        monkeypatch.setattr(Path, "lstat", linked_stat)
        sibling = original
    assert store.get(FIRST) is None
    assert not store.put(FIRST, b"changed")
    cache(tmp_path, ttl=0).prune()
    assert original.read_bytes() == sibling.read_bytes() == before
