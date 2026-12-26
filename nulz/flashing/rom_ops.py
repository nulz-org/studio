"""ROM image diffing, erase-block geometry, size formatting, and atomic backup storage."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.flashing.types import (
    FlashCapabilities,
    FlashCompareReport,
    FlashDiffRegion,
)
from nulz.flashing.utils import _commit_temp_file, _fsync_dir

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_DIFF_REGIONS = 256


def _sha256_hex(data: bytes | bytearray) -> str:
    return hashlib.sha256(data).hexdigest()


def _format_size(num_bytes: int) -> str:
    """Format exact byte sizes cleanly for humans (e.g. '1.5 MB', '1.0 MB', '4 KB')."""
    if num_bytes <= 0:
        return "0 B"
    if num_bytes >= 1024 * 1024 and (num_bytes % (1024 * 64) == 0):
        mb = num_bytes / (1024 * 1024)
        return f"{mb:.1f} MB" if abs(mb * 10 - round(mb * 10)) < 1e-6 else f"{mb:.2f} MB"
    if num_bytes >= 1024 and (num_bytes % 1024 == 0):
        return f"{num_bytes // 1024} KB"
    return f"{num_bytes} B"


def _format_progress_size(num_bytes: int) -> str:
    """Format transfer progress byte counts cleanly (e.g. '60.1 KB', '95.5 KB', '1.0 MB')."""
    if num_bytes <= 0:
        return "0 B"
    if num_bytes >= 1024 * 1024:
        mb = num_bytes / (1024 * 1024)
        return f"{mb:.1f} MB" if abs(mb * 10 - round(mb * 10)) < 1e-6 else f"{mb:.2f} MB"
    if num_bytes >= 1024:
        if num_bytes % 1024 == 0:
            return f"{num_bytes // 1024} KB"
        return f"{num_bytes / 1024.0:.1f} KB"
    return f"{num_bytes} B"


def provider_capabilities(provider: Any) -> FlashCapabilities:  # noqa: ANN401
    """Query ``provider.capabilities()`` or ``provider.capabilities`` with fail-closed defaults."""
    cap_attr = getattr(provider, "capabilities", None)
    if isinstance(cap_attr, FlashCapabilities):
        return cap_attr
    if callable(cap_attr):
        caps = cap_attr()
        if isinstance(caps, FlashCapabilities):
            return caps
    return FlashCapabilities(
        supports_read=callable(getattr(provider, "read_rom", None)),
        supports_verify=callable(getattr(provider, "verify_rom", None)),
        supports_write=callable(getattr(provider, "write_rom", None)),
        supports_block_write=callable(getattr(provider, "write_blocks", None)),
        supports_recovery=callable(getattr(provider, "recover_ecu", None))
        or callable(getattr(provider, "write_rom", None)),
        supports_eeprom=callable(getattr(provider, "read_eeprom", None)),
        supports_reboot=callable(getattr(provider, "reboot_ecu", None)),
        write_hardware_qualified=False,
        read_only_default=True,
    )


def _validate_erase_blocks(
    erase_blocks: tuple[tuple[int, int], ...] | list[tuple[int, int]],
    *,
    expected_size: int | None = None,
    require_contiguous: bool = False,
) -> tuple[tuple[int, int], ...]:
    blocks = tuple((int(s), int(e)) for s, e in erase_blocks)
    prev_end = -1
    for idx, (start, end) in enumerate(blocks):
        if start < 0 or end <= start:
            raise ValueError(f"invalid erase block {idx}: ({start:#x}, {end:#x})")
        if require_contiguous:
            expected_start = 0 if idx == 0 else prev_end
            if start != expected_start:
                raise ValueError(
                    "erase blocks must cover [0, image_size) contiguously without gaps/overlaps "
                    f"at index {idx}: ({start:#x}, {end:#x}), expected start {expected_start:#x}"
                )
        elif start < prev_end:
            raise ValueError(
                f"erase blocks must be sorted and non-overlapping at index {idx}: "
                f"({start:#x}, {end:#x}) < {prev_end:#x}"
            )
        prev_end = end
    if (
        require_contiguous
        and blocks
        and expected_size is not None
        and expected_size > 0
        and blocks[-1][1] != expected_size
    ):
        raise ValueError(
            f"erase blocks end ({blocks[-1][1]:#x}) != target image size ({expected_size:#x})"
        )
    return blocks


def _block_index_for_offset(
    offset: int,
    *,
    block_size: int,
    erase_blocks: tuple[tuple[int, int], ...] = (),
) -> int:
    if erase_blocks:
        lo = 0
        hi = len(erase_blocks) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            s, e = erase_blocks[mid]
            if offset < s:
                hi = mid - 1
            elif offset >= e:
                lo = mid + 1
            else:
                return mid
        return len(erase_blocks)
    return offset // block_size


def _total_blocks_for_image(
    image_size: int,
    *,
    block_size: int,
    erase_blocks: tuple[tuple[int, int], ...] = (),
) -> int:
    if erase_blocks:
        return len(erase_blocks)
    return max(1, (image_size + block_size - 1) // block_size)


def _compute_writable_blocks(
    caps: FlashCapabilities,
    image_size: int,
    total_blocks: int,
    *,
    cal_only: bool = False,
) -> tuple[int, ...]:
    prot = max(0, int(caps.protected_prefix_bytes or 0))
    cal_range = caps.cal_region_range
    cal_start = cal_range[0] if cal_range is not None else prot
    cal_end = cal_range[1] if cal_range is not None else None
    out: list[int] = []
    if caps.erase_blocks:
        for idx, (b_start, b_end) in enumerate(caps.erase_blocks):
            if b_start < prot and b_end <= prot:
                continue
            if cal_only and cal_end is not None and (b_end <= cal_start or b_start >= cal_end):
                continue
            out.append(idx)
        return tuple(out)
    blk_sz = max(1, int(caps.block_size or 0x1000))
    for idx in range(total_blocks):
        b_start = idx * blk_sz
        b_end = min(image_size, b_start + blk_sz)
        if b_end <= prot:
            continue
        if cal_only and cal_end is not None and (b_end <= cal_start or b_start >= cal_end):
            continue
        out.append(idx)
    return tuple(out)


def _add_tail_diff_blocks(
    diff_blocks: set[int],
    common_len: int,
    max_len: int,
    bsize: int,
    norm_blocks: tuple[tuple[int, int], ...],
) -> None:
    if norm_blocks:
        covered_tail = 0
        for bidx, (s, e) in enumerate(norm_blocks):
            if e > common_len and s < max_len:
                diff_blocks.add(bidx)
                covered_tail += min(e, max_len) - max(s, common_len)
        if covered_tail < (max_len - common_len):
            diff_blocks.add(len(norm_blocks))
        return
    for offset in range(common_len, max_len, bsize):
        diff_blocks.add(offset // bsize)
    diff_blocks.add((max_len - 1) // bsize)


def _scan_common_diff_runs(
    ecu: bytes,
    img: bytes,
    *,
    bsize: int,
    norm_blocks: tuple[tuple[int, int], ...],
    start_offset: int = 0,
) -> tuple[int, list[FlashDiffRegion], bool, set[int]]:
    common_len = min(len(ecu), len(img))
    max_len = max(len(ecu), len(img))
    diff_bytes = max_len - common_len
    regions: list[FlashDiffRegion] = []
    truncated = False
    diff_blocks: set[int] = set()

    def _append_region(offset: int, length: int) -> None:
        nonlocal truncated
        if len(regions) < _MAX_DIFF_REGIONS:
            blk = _block_index_for_offset(offset, block_size=bsize, erase_blocks=norm_blocks)
            regions.append(FlashDiffRegion(offset=offset, length=length, block_index=blk))
        else:
            truncated = True

    run_start: int | None = None
    for idx in range(start_offset, common_len):
        if ecu[idx] != img[idx]:
            diff_bytes += 1
            diff_blocks.add(
                _block_index_for_offset(idx, block_size=bsize, erase_blocks=norm_blocks)
            )
            if run_start is None:
                run_start = idx
        elif run_start is not None:
            _append_region(run_start, idx - run_start)
            run_start = None
    if max_len > common_len:
        start = run_start if run_start is not None else common_len
        _append_region(start, max_len - start)
        _add_tail_diff_blocks(diff_blocks, common_len, max_len, bsize, norm_blocks)
    elif run_start is not None:
        _append_region(run_start, common_len - run_start)
    return diff_bytes, regions, truncated, diff_blocks


def compare_rom_images(
    ecu_bytes: bytes | bytearray,
    image_bytes: bytes | bytearray,
    *,
    block_size: int = 0x10000,
    erase_blocks: tuple[tuple[int, int], ...] = (),
    ignore_prefix_bytes: int = 0,
) -> FlashCompareReport:
    """Compare ECU readback bytes against a candidate ROM image and erase blocks.

    When ``ignore_prefix_bytes > 0`` (e.g. a flasher's immutable bootloader
    ``protected_prefix_bytes``), bytes in ``[0, ignore_prefix_bytes)`` are
    excluded from ``differing_bytes``, ``diff_regions``, and ``differing_blocks``
    so immutable low-ROM differences never schedule writes to protected blocks.
    """
    ecu = bytes(ecu_bytes)
    img = bytes(image_bytes)
    norm_blocks = _validate_erase_blocks(erase_blocks) if erase_blocks else ()
    bsize = int(block_size)
    if not norm_blocks and bsize <= 0:
        raise ValueError(f"block_size must be positive, got {block_size}")
    ignore_prefix = int(ignore_prefix_bytes)
    if ignore_prefix < 0:
        raise ValueError(f"ignore_prefix_bytes must be non-negative, got {ignore_prefix_bytes}")
    ecu_sha = _sha256_hex(ecu)
    img_sha = _sha256_hex(img)
    start_offset = min(ignore_prefix, len(ecu), len(img))

    if len(ecu) == len(img) and ecu[start_offset:] == img[start_offset:]:
        return FlashCompareReport(
            ecu_sha256=ecu_sha,
            image_sha256=img_sha,
            ecu_size=len(ecu),
            image_size=len(img),
            identical=True,
            differing_bytes=0,
            diff_regions=(),
            differing_blocks=(),
            block_size=bsize,
            diff_regions_truncated=False,
        )

    diff_bytes, regions, truncated, diff_blocks = _scan_common_diff_runs(
        ecu, img, bsize=bsize, norm_blocks=norm_blocks, start_offset=start_offset
    )
    return FlashCompareReport(
        ecu_sha256=ecu_sha,
        image_sha256=img_sha,
        ecu_size=len(ecu),
        image_size=len(img),
        identical=False,
        differing_bytes=diff_bytes,
        diff_regions=tuple(regions),
        differing_blocks=tuple(sorted(diff_blocks)),
        block_size=bsize,
        diff_regions_truncated=truncated,
    )


def format_compare_summary(
    report: FlashCompareReport,
    *,
    protected_prefix_bytes: int = 0,
) -> str:
    """Build a human-readable summary line for a ``FlashCompareReport``."""
    prot_end = max(0, int(protected_prefix_bytes or 0))
    if report.identical:
        if report.ecu_sha256 == report.image_sha256:
            return "ECU flash and target image are byte-identical."
        if prot_end > 0 and report.ecu_size > prot_end:
            return (
                f"Writable flash [0x{prot_end:X}..end] is identical "
                f"(only immutable low-ROM < 0x{prot_end:X} differs)."
            )
        if prot_end > 0:
            return (
                "No writable flash bytes differ "
                f"(entire image falls within immutable low-ROM < 0x{prot_end:X})."
            )
        return "Writable flash region is identical (ignored prefix bytes differ)."
    return (
        f"{report.differing_bytes} byte(s) differ across "
        f"{len(report.differing_blocks)} erase block(s): "
        + ", ".join(str(b) for b in report.differing_blocks)
    )


def _compute_planned_block_progress(
    done: int,
    total: int,
    blocks: Sequence[int],
    caps: FlashCapabilities,
) -> tuple[int, int]:
    blk_total = len(blocks)
    if done <= 0:
        return 0, blk_total
    if done >= total:
        return blk_total, blk_total
    if caps.erase_blocks:
        accum = 0
        for idx, blk in enumerate(blocks, start=1):
            if 0 <= blk < len(caps.erase_blocks):
                b_start, b_end = caps.erase_blocks[blk]
                accum += max(1, b_end - b_start)
            else:
                accum += max(1, int(caps.block_size or 0x1000))
            if done <= accum:
                return idx, blk_total
    blk_idx = min(blk_total, max(1, (done * blk_total + total - 1) // total))
    return blk_idx, blk_total


def _compute_block_progress(
    done: int,
    total: int,
    blocks: Sequence[int] | None,
    caps: FlashCapabilities,
) -> tuple[int | None, int | None]:
    """Derive 1-based (block_index, block_total) from byte progress and block geometry."""
    if total <= 0:
        return None, None
    if blocks is not None and blocks:
        return _compute_planned_block_progress(done, total, blocks, caps)
    if caps.erase_blocks:
        blk_total = len(caps.erase_blocks)
        if done <= 0:
            return 0, blk_total
        for idx, (_s, end) in enumerate(caps.erase_blocks, start=1):
            if done <= end:
                return idx, blk_total
        return blk_total, blk_total
    blk_sz = max(1, int(caps.block_size or 0x1000))
    blk_total = max(1, (total + blk_sz - 1) // blk_sz)
    blk_idx = min(blk_total, max(0, (done + blk_sz - 1) // blk_sz))
    return blk_idx, blk_total


def _atomic_write_bytes(target: Path, payload: bytes, *, exclusive: bool = False) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    tmp_path = Path(tmp_name)
    fd_owned = True
    try:
        fh_ctx = os.fdopen(fd, "wb")
        fd_owned = False
        with fh_ctx as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        _commit_temp_file(tmp_path, target, payload, overwrite=not exclusive)
        _fsync_dir(target.parent)
    except BaseException:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _check_existing_or_parent_dir(resolved: Path) -> tuple[bool, str]:
    if resolved.exists() or resolved.is_symlink():
        if not resolved.is_dir():
            return False, f"Backup path exists and is not a directory: {resolved}"
        if not os.access(resolved, os.W_OK | os.X_OK):
            return False, f"Backup directory is not writable: {resolved}"
        return True, f"Backup directory ready: {resolved}"
    probe = resolved.parent
    while probe != probe.parent and not (probe.exists() or probe.is_symlink()):
        probe = probe.parent
    if not probe.is_dir():
        return False, f"Backup parent path is not a directory: {probe}"
    if not os.access(probe, os.W_OK | os.X_OK):
        return False, f"Backup parent directory is not writable: {probe}"
    return True, f"Backup directory ready (will create under {probe}): {resolved}"


def _check_backup_dir_writable(path: Path | str) -> tuple[bool, str]:
    """Check whether ``path`` (or its nearest existing parent) is a writable directory."""
    if isinstance(path, str) and not path.strip():
        return False, "Backup directory path is empty."
    try:
        resolved = Path(path).expanduser()
        result = _check_existing_or_parent_dir(resolved)
    except OSError as exc:
        return False, f"Backup directory check failed: {exc}"
    else:
        return result


def _try_write_backup_pair(
    cand_bin: Path,
    cand_meta: Path,
    payload: bytes,
    meta_doc: dict[str, Any],
    digest: str,
) -> bool:
    if cand_bin.exists() or cand_bin.is_symlink() or cand_meta.exists() or cand_meta.is_symlink():
        return False
    try:
        _atomic_write_bytes(cand_bin, payload, exclusive=True)
    except FileExistsError:
        return False
    try:
        verified = cand_bin.read_bytes()
    except BaseException:
        cand_bin.unlink(missing_ok=True)
        raise
    if len(verified) != len(payload) or _sha256_hex(verified) != digest:
        cand_bin.unlink(missing_ok=True)
        raise OSError(f"backup verification failed for {cand_bin}")
    meta_bytes = (json.dumps(meta_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        _atomic_write_bytes(cand_meta, meta_bytes, exclusive=True)
    except FileExistsError:
        cand_bin.unlink(missing_ok=True)
        return False
    except BaseException:
        cand_bin.unlink(missing_ok=True)
        raise
    return True


def write_atomic_backup(  # noqa: PLR0913
    rom_bytes: bytes | bytearray,
    backup_dir: Path | str,
    *,
    ecu_id: str = "",
    rom_id: str = "",
    provider_id: str = "",
    extra_meta: Mapping[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Persist an ECU readback backup atomically without overwriting existing backups."""
    payload = bytes(rom_bytes)
    if not payload:
        raise ValueError("cannot write empty ROM backup")
    root = Path(backup_dir).expanduser()
    root.mkdir(parents=True, exist_ok=True)

    digest = _sha256_hex(payload)
    tag = _SAFE_FILENAME_RE.sub("_", (rom_id or ecu_id or "ecu").strip())[:32].strip("._-") or "ecu"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base_name = f"{tag}_{stamp}_{digest[:8]}"

    # Validate extra_meta serialization BEFORE creating any file on disk.
    extra_copy = dict(extra_meta) if extra_meta is not None and extra_meta else None
    if extra_copy is not None:
        json.dumps(extra_copy)

    for counter in range(10000):
        suffix = "" if counter == 0 else f"_{counter}"
        cand_bin = root / f"{base_name}{suffix}.bin"
        cand_meta = cand_bin.with_suffix(".meta.json")
        meta_doc: dict[str, Any] = {
            "created_utc": stamp,
            "ecu_id": ecu_id,
            "rom_id": rom_id,
            "provider_id": provider_id,
            "size_bytes": len(payload),
            "sha256": digest,
            "file": cand_bin.name,
        }
        if extra_copy is not None:
            meta_doc["extra"] = extra_copy
        if _try_write_backup_pair(cand_bin, cand_meta, payload, meta_doc, digest):
            return cand_bin, cand_meta
    raise OSError(f"could not allocate unique backup filename in {root}")


__all__ = [
    "compare_rom_images",
    "format_compare_summary",
    "provider_capabilities",
    "write_atomic_backup",
]
