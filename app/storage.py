"""Filesystem helpers: verified cold->hot copy and safe cleanup."""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Callable

from .errors import ChecksumMismatch

ProgressCallback = Callable[[int, int], None]


def copy_verified(
    src: Path,
    dst_tmp: Path,
    expected_size: int,
    expected_sha256: str,
    chunk_size: int = 1 << 20,
    progress: ProgressCallback | None = None,
) -> str:
    """Copy ``src`` to ``dst_tmp`` while streaming a SHA-256 digest.

    The destination is a temporary path (caller renames it atomically only
    after this function returns successfully).  On any size/digest mismatch a
    :class:`ChecksumMismatch` is raised; the caller owns cleanup of ``dst_tmp``
    and its parent retrieval directory.

    Returns the computed hex digest.
    """
    digest = hashlib.sha256()
    copied = 0
    dst_tmp.parent.mkdir(parents=True, exist_ok=True)

    with src.open("rb") as src_f, dst_tmp.open("wb") as dst_f:
        while True:
            block = src_f.read(chunk_size)
            if not block:
                break
            dst_f.write(block)
            digest.update(block)
            copied += len(block)
            if progress is not None:
                progress(copied, expected_size)
        dst_f.flush()
        os.fsync(dst_f.fileno())

    # Durably persist the directory entry before the atomic rename.
    try:
        dir_fd = os.open(str(dst_tmp.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        # Some filesystems (e.g. certain tmpfs/CI mounts) do not support
        # directory fsync; the data file itself was already fsynced.
        pass

    actual_digest = digest.hexdigest()
    if copied != expected_size:
        raise ChecksumMismatch(
            f"copied size mismatch: expected={expected_size} actual={copied}",
            details={
                "field": "size_bytes",
                "expected": expected_size,
                "actual": copied,
                "temp_path": str(dst_tmp),
            },
        )
    if actual_digest != expected_sha256.lower():
        raise ChecksumMismatch(
            "copied payload sha256 mismatch during cold->hot copy",
            details={
                "field": "sha256",
                "expected": expected_sha256.lower(),
                "actual": actual_digest,
                "temp_path": str(dst_tmp),
            },
        )
    return actual_digest


def atomic_replace(src: Path, dst: Path) -> None:
    """Atomically rename ``src`` over ``dst`` (same directory/filesystem)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst)
    try:
        dir_fd = os.open(str(dst.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def remove_path(path: Path) -> None:
    """Best-effort removal of a file or directory tree."""
    if path.is_symlink() or path.is_file():
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def wipe_directory_contents(root: Path) -> None:
    """Remove every child of ``root`` (used for hot-cache reconciliation)."""
    root.mkdir(parents=True, exist_ok=True)
    for child in root.iterdir():
        remove_path(child)
