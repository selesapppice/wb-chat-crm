"""Bounded local storage for already validated WB media. No URLs or credentials on disk."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path


_KEY = re.compile(r"[0-9a-f]{64}")
_ENTRY = re.compile(r"wbcrm-media-v1-[0-9a-f]{64}\.bin")
_PARTIAL = re.compile(r"\.wbcrm-media-v1-[0-9a-f]{64}-[a-z0-9_]+\.part")
_DIGEST_SIZE = hashlib.sha256().digest_size
# A single CRM process can have several worker threads and several cache instances.
_lock = threading.Lock()


def _regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _reparse_point(info)


def _reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _checksum(key: str, data: bytes) -> bytes:
    digest = hashlib.sha256(bytes.fromhex(key))
    digest.update(data)
    return digest.digest()


class MediaCache:
    """Each entry contains its key-bound digest and media, published in one rename.

    The quota counts both. File modification time records publication, never access.
    Reads touch just their own file. Startup and scheduled pruning also cover idle days.
    """

    def __init__(self, directory: Path, *, ttl_seconds: int, max_bytes: int, reserve_bytes: int):
        if min(ttl_seconds, max_bytes, reserve_bytes) < 0:
            raise ValueError("Media cache limits must be nonnegative")
        self.directory = Path(directory)
        self.ttl_seconds = ttl_seconds
        self.max_bytes = max_bytes
        self.reserve_bytes = reserve_bytes

    def _path(self, key: str) -> Path:
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise ValueError("Expected a lowercase SHA-256 key")
        return self.directory / f"wbcrm-media-v1-{key}.bin"

    def _usable_directory(self) -> bool:
        info = self.directory.lstat()
        return stat.S_ISDIR(info.st_mode) and not _reparse_point(info)

    def _expired(self, info: os.stat_result, now: float) -> bool:
        return not 0 <= now - info.st_mtime < self.ttl_seconds

    def get(self, key: str, *, read_only: bool = False) -> bytes | None:
        path = self._path(key)
        with _lock:
            try:
                if not self._usable_directory():
                    return None
                info = path.lstat()
                if not _regular(info):
                    return None
                if self._expired(info, time.time()) or not _DIGEST_SIZE < info.st_size <= self.max_bytes:
                    if not read_only:
                        path.unlink()
                    return None
                with path.open("rb") as handle:
                    expected = handle.read(_DIGEST_SIZE)
                    data = handle.read(info.st_size - _DIGEST_SIZE + 1)
                if len(data) == info.st_size - _DIGEST_SIZE and expected == _checksum(key, data):
                    return data
                if not read_only:
                    path.unlink()
            except OSError:
                pass
        return None

    def _make_room(self, incoming: int = 0, replace: Path | None = None) -> None:
        now = time.time()
        retained = []
        total = incoming
        for path in self.directory.iterdir():
            partial = _PARTIAL.fullmatch(path.name)
            if not partial and not _ENTRY.fullmatch(path.name):
                continue
            info = path.lstat()
            if not _regular(info):
                if path == replace:
                    raise OSError("Unsafe cache destination")
                continue
            if partial or self._expired(info, now) or info.st_size <= _DIGEST_SIZE:
                path.unlink()
            elif path != replace:
                retained.append((info.st_mtime_ns, path, info.st_size))
                total += info.st_size
        if total > self.max_bytes:
            for _, path, size in sorted(retained):
                path.unlink()
                total -= size
                if total <= self.max_bytes:
                    break

    def prune(self) -> None:
        with _lock, suppress(OSError):
            if self._usable_directory():
                self._make_room()

    def put(self, key: str, data: bytes) -> bool:
        path = self._path(key)
        size = _DIGEST_SIZE + len(data)
        if not data or not self.ttl_seconds or size > self.max_bytes:
            return False
        with _lock:
            temporary = None
            try:
                self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                if not self._usable_directory():
                    return False
                # Reserve space for the entire temporary copy, even on replacement.
                if shutil.disk_usage(self.directory).free < self.reserve_bytes + size:
                    return False
                self._make_room(size, path)
                with tempfile.NamedTemporaryFile(dir=self.directory, prefix=f".wbcrm-media-v1-{key}-",
                                                 suffix=".part", delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(_checksum(key, data))
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                if shutil.disk_usage(self.directory).free < self.reserve_bytes:
                    return False
                os.replace(temporary, path)
                return True
            except OSError:
                return False
            finally:
                if temporary is not None:
                    with suppress(OSError):
                        temporary.unlink(missing_ok=True)
