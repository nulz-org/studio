"""Generic flashing utilities: CRC-16-CCITT (reflected) and atomic backup persistence."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from nulz.flashing.types import FlashSafetyError

if TYPE_CHECKING:
    from nulz.flashing.types import FlashEcuIdentity

_SEGMENT_UNSAFE_RE = re.compile(r"[^A-Za-z0-9-]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")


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


def sanitize_filename_segment(raw: str) -> str:
    """Sanitize a single filename stem segment so it contains no dots or unsafe characters."""
    cleaned = _SEGMENT_UNSAFE_RE.sub("_", raw.strip())
    cleaned = _MULTI_UNDERSCORE_RE.sub("_", cleaned)
    return cleaned.strip("_-")


def _format_filename_size(num_bytes: int) -> str:
    """Format an image byte count into a compact, dot-free token (e.g. '1_5MB', '4KB')."""
    if num_bytes <= 0:
        return ""
    if num_bytes >= 1024 * 1024 and (num_bytes % (1024 * 64) == 0):
        if num_bytes % (1024 * 1024) == 0:
            return f"{num_bytes // (1024 * 1024)}MB"
        mb = num_bytes / (1024 * 1024)
        mb_str = f"{mb:.1f}" if abs(mb * 10 - round(mb * 10)) < 1e-6 else f"{mb:.2f}"
        mb_str = mb_str.rstrip("0").rstrip(".")
        return f"{mb_str.replace('.', '_')}MB"
    if num_bytes >= 1024 and (num_bytes % 1024 == 0):
        return f"{num_bytes // 1024}KB"
    return f"{num_bytes}B"


def _resolve_filename_timestamp(timestamp: dt.datetime | str | None) -> str:
    if isinstance(timestamp, dt.datetime):
        return timestamp.strftime("%Y%m%d-%H%M%S")
    if isinstance(timestamp, str):
        cleaned = sanitize_filename_segment(timestamp)
        if cleaned:
            return cleaned
    return dt.datetime.now(tz=dt.UTC).astimezone().strftime("%Y%m%d-%H%M%S")


def default_readback_filename(  # noqa: PLR0913
    identity: FlashEcuIdentity | None = None,
    *,
    kind: Literal["rom", "eeprom"] = "rom",
    provider_id: str = "",
    provider_name: str = "",
    image_size: int = 0,
    timestamp: dt.datetime | str | None = None,
) -> str:
    """Build a descriptive, dot-free default filename for ROM or EEPROM readbacks.

    Template: ``{id}_{mcu}_{size}_{cal_id}_{YYYYMMDD-HHMMSS}_{read|eeprom}.bin``.
    Unavailable segments are omitted, duplicate ``cal_id`` is dropped, and every
    stem segment has dots and punctuation replaced so only the trailing ``.bin``
    extension contains a dot.
    """
    raw_id = ""
    if identity is not None:
        raw_id = (identity.rom_id or "").strip() or (identity.ecu_id or "").strip()
    id_seg = sanitize_filename_segment(raw_id)
    if not id_seg:
        id_seg = (
            sanitize_filename_segment(provider_id)
            or sanitize_filename_segment(provider_name)
            or "ecu"
        )

    parts: list[str] = [id_seg]

    mcu_seg = sanitize_filename_segment(identity.mcu) if identity is not None else ""
    if mcu_seg and mcu_seg.casefold() != id_seg.casefold():
        parts.append(mcu_seg)

    eff_size = (
        int(identity.rom_size)
        if kind == "rom" and identity is not None and int(identity.rom_size) > 0
        else int(image_size)
    )
    size_seg = _format_filename_size(eff_size)
    if size_seg:
        parts.append(size_seg)

    raw_cal = ""
    if identity is not None and identity.extra:
        raw_cal = str(identity.extra.get("cal_id") or "").strip()
    cal_seg = sanitize_filename_segment(raw_cal)
    if cal_seg and cal_seg.casefold() not in {p.casefold() for p in parts}:
        parts.append(cal_seg)

    parts.append(_resolve_filename_timestamp(timestamp))
    suffix = "eeprom" if kind == "eeprom" else "read"
    parts.append(suffix)
    return f"{'_'.join(parts)}.bin"


__all__ = [
    "crc16_ccitt_reflected",
    "default_readback_filename",
    "sanitize_filename_segment",
    "save_atomic_backup",
]
