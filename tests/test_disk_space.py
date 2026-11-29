# SPDX-License-Identifier: Apache-2.0
"""Free-space reads must not wrap on volumes larger than 2 TiB.

On macOS ``shutil.disk_usage()`` uses ``statvfs(3)``, whose block counts are
32-bit. A 18 TiB NFS export therefore reads as ~336 GiB and a model that fits
gets refused with "Not enough free space in the model folder".
"""

import struct

import pytest

from omlx.utils import disk_space


def _fake_statfs(total_bytes: int, free_bytes: int, bsize: int = 512) -> bytes:
    blocks = total_bytes // bsize
    avail = free_bytes // bsize
    raw = bytearray(disk_space._STATFS_BUFFER)
    struct.pack_into("<I", raw, disk_space._STATFS_BSIZE, bsize)
    struct.pack_into("<q", raw, disk_space._STATFS_BLOCKS, blocks)
    struct.pack_into("<q", raw, disk_space._STATFS_BFREE, avail)
    struct.pack_into("<q", raw, disk_space._STATFS_BAVAIL, avail)
    return bytes(raw)


class _FakeLibc:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.calls = 0

    def statfs(self, path, buffer) -> int:
        self.calls += 1
        buffer.raw = self.payload
        return 0


@pytest.fixture
def fake_statfs(monkeypatch):
    """Make ``disk_space`` read a fake 64-bit statfs as if on macOS."""

    def install(total_bytes: int, free_bytes: int):
        fake = _FakeLibc(_fake_statfs(total_bytes, free_bytes))
        monkeypatch.setattr(disk_space.sys, "platform", "darwin")
        monkeypatch.setattr(disk_space, "_load_libc", lambda: fake)
        return fake

    return install


def test_large_nfs_export_reports_full_size(fake_statfs, tmp_path):
    total = 18 * 1024**4
    free = 14 * 1024**4
    fake = fake_statfs(total, free)

    usage = disk_space.disk_usage(tmp_path)

    assert usage.total == total
    assert usage.free == free
    assert usage.used == total - free
    assert fake.calls == 1


def test_model_that_fits_the_export_is_accepted(fake_statfs, tmp_path):
    fake_statfs(18 * 1024**4, 14 * 1024**4)

    assert disk_space.free_bytes(tmp_path) > 100 * 1024**3


def test_falls_back_when_statfs_fails(monkeypatch, tmp_path):
    class Broken:
        def statfs(self, path, buffer) -> int:
            return -1

    monkeypatch.setattr(disk_space.sys, "platform", "darwin")
    monkeypatch.setattr(disk_space, "_load_libc", lambda: Broken())

    usage = disk_space.disk_usage(tmp_path)

    assert usage.total > 0
    assert usage.free <= usage.total


def test_missing_directory_measures_nearest_parent(fake_statfs, tmp_path):
    fake_statfs(4 * 1024**4, 3 * 1024**4)

    assert disk_space.free_bytes(tmp_path / "not" / "created" / "yet") == 3 * 1024**4
