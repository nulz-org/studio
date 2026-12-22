"""Generic flashing utilities: CRC-16-CCITT (reflected) and atomic backup persistence."""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
from pathlib import Path

from nulz.flashing.types import FlashSafetyError


def _build_crc16_reflected_table() -> tuple[int, ...]:
    tbl: list[int] = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
        tbl.append(crc & 0xFFFF)
    return tuple(tbl)


_CRC16_REFLECTED_TABLE: tuple[int, ...] = _build_crc16_reflected_table()


def crc16_ccitt_reflected(
    data: bytes | bytearray | memoryview,
    init: int = 0xFFFF,
) -> int:
    """Compute reflected LSB-first CRC-16-CCITT (poly ``0x8408``, default init ``0xFFFF``).

    Returns the raw (uninverted) 16-bit register value.
    """
    crc = int(init) & 0xFFFF
    table = _CRC16_REFLECTED_TABLE
    raw: bytes = bytes(data)
    for byte in raw:
        crc = (crc >> 8) ^ table[(crc ^ int(byte)) & 0xFF]
    return int(crc & 0xFFFF)


def _fsync_dir(directory: Path) -> None:
    if not hasattr(os, "O_RDONLY"):
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)


def _write_exclusive_fallback(target: Path, payload: bytes) -> None:
    ex_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    ex_fd = os.open(str(target), ex_flags, 0o600)
    ex_owned = True
    try:
        ex_ctx = os.fdopen(ex_fd, "wb")
        ex_owned = False
        with ex_ctx as efh:
            efh.write(payload)
            efh.flush()
            os.fsync(efh.fileno())
    except BaseException:
        if ex_owned:
            with contextlib.suppress(OSError):
                os.close(ex_fd)
        target.unlink(missing_ok=True)
        raise


def _commit_temp_file(tmp_path: Path, target: Path, payload: bytes, *, overwrite: bool) -> None:
    if overwrite:
        tmp_path.replace(target)
        return
    try:
        os.link(tmp_path, target)
    except FileExistsError:
        raise
    except OSError:
        _write_exclusive_fallback(target, payload)
    with contextlib.suppress(OSError):
        tmp_path.unlink(missing_ok=True)


def save_atomic_backup(
    data: bytes | bytearray,
    path: Path | str,
    *,
    overwrite: bool = True,
) -> Path:
    """Atomically write ``data`` to ``path``, fsync file and parent dir, and verify SHA-256.

    When ``overwrite=False``, refuses to overwrite an existing file or symlink
    (raises ``FileExistsError``).
    """
    payload = bytes(data)
    expected_sha = hashlib.sha256(payload).hexdigest()
    target = Path(path)
    if not overwrite and (target.exists() or target.is_symlink()):
        raise FileExistsError(f"backup destination already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    fd_owned = True
    try:
        handle_ctx = os.fdopen(fd, "wb")
        fd_owned = False
        with handle_ctx as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _commit_temp_file(tmp_path, target, payload, overwrite=overwrite)
        _fsync_dir(target.parent)
    except BaseException:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    if actual_sha != expected_sha:
        raise FlashSafetyError(
            f"backup SHA-256 verification failed for {target}: {actual_sha} != {expected_sha}"
        )
    return target


__all__ = [
    "crc16_ccitt_reflected",
    "save_atomic_backup",
]
