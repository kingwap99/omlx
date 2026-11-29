# SPDX-License-Identifier: Apache-2.0
"""Free-space reads that stay correct on very large and network volumes.

``shutil.disk_usage()`` goes through ``statvfs(3)``. On macOS that structure
carries 32-bit block counts, so any volume over 2 TiB wraps: but ``f_bsize``
is a multiple of 512 and ``f_frsize`` is 512, so the wrap shows up as a much
smaller ``total``/``free`` than ``df`` reports. An NFS export of 18 TiB reads
as ~336 GiB, and a model that fits in the export gets rejected with
"Not enough free space in the model folder".

The kernel's ``statfs(2)`` keeps 64-bit block counts, which is what ``df``
uses. These helpers prefer it on macOS and fall back to ``shutil`` everywhere
else (including Linux, where ``statfs`` has a different layout).

Usage:
    from omlx.utils.disk_space import disk_usage, free_bytes

    free = free_bytes(model_dir)
    usage = disk_usage(model_dir)  # .total / .used / .free, like shutil
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import shutil
import sys
from pathlib import Path

__all__ = ["DiskUsage", "disk_usage", "free_bytes", "nearest_existing"]


class DiskUsage:
    """Bytes on a filesystem, with the ``shutil.disk_usage`` attribute names."""

    __slots__ = ("total", "used", "free")

    def __init__(self, total: int, used: int, free: int) -> None:
        self.total = total
        self.used = used
        self.free = free

    def __iter__(self):
        return iter((self.total, self.used, self.free))

    def __getitem__(self, index: int) -> int:
        return (self.total, self.used, self.free)[index]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, DiskUsage):
            return tuple(self) == tuple(other)
        if isinstance(other, tuple):
            return tuple(self) == other
        return NotImplemented

    def __repr__(self) -> str:
        return (
            f"DiskUsage(total={self.total}, used={self.used}, "
            f"free={self.free})"
        )


# struct statfs on Darwin (64-bit inode ABI): two uint32 then five uint64.
_STATFS_BSIZE = 0
_STATFS_BLOCKS = 8
_STATFS_BFREE = 16
_STATFS_BAVAIL = 24
_STATFS_BUFFER = 4096

_libc: ctypes.CDLL | None = None
_libc_loaded = False


def _load_libc() -> ctypes.CDLL | None:
    global _libc, _libc_loaded
    if not _libc_loaded:
        _libc_loaded = True
        name = ctypes.util.find_library("c") or "libSystem.B.dylib"
        try:
            _libc = ctypes.CDLL(name, use_errno=True)
        except OSError:
            _libc = None
    return _libc


def _darwin_statfs_bytes(path: str | bytes) -> tuple[int, int, int] | None:
    """``(total, used, free)`` from 64-bit ``statfs``, or None if unusable."""
    libc = _load_libc()
    if libc is None or not hasattr(libc, "statfs"):
        return None
    buffer = ctypes.create_string_buffer(_STATFS_BUFFER)
    raw = os.fsencode(path)
    if libc.statfs(ctypes.c_char_p(raw), buffer) != 0:
        return None
    bsize = int.from_bytes(buffer.raw[_STATFS_BSIZE:_STATFS_BSIZE + 4], "little")
    if bsize <= 0:
        return None
    blocks = int.from_bytes(buffer.raw[_STATFS_BLOCKS:_STATFS_BLOCKS + 8], "little")
    free_blocks = int.from_bytes(
        buffer.raw[_STATFS_BAVAIL:_STATFS_BAVAIL + 8], "little"
    )
    total = blocks * bsize
    free = free_blocks * bsize
    if total <= 0 or free > total:
        return None
    return total, total - free, free


def nearest_existing(path: str | Path) -> Path:
    """``path`` or its closest parent that exists, for stat-ing a future dir."""
    candidate = Path(path).expanduser()
    while not candidate.exists() and candidate.parent != candidate:
        candidate = candidate.parent
    return candidate


def disk_usage(path: str | Path) -> DiskUsage:
    """Bytes on the filesystem holding ``path``; 64-bit correct on macOS.

    Raises ``OSError`` when the path cannot be measured, matching
    ``shutil.disk_usage`` so existing error handling keeps working.
    """
    if sys.platform == "darwin":
        measured = _darwin_statfs_bytes(os.fspath(path))
        if measured is not None:
            return DiskUsage(*measured)
    total, used, free = shutil.disk_usage(path)
    return DiskUsage(total, used, free)


def free_bytes(path: str | Path) -> int:
    """Free bytes at ``path``, walking up to the nearest existing parent."""
    try:
        return int(disk_usage(nearest_existing(path)).free)
    except OSError:
        return 0
