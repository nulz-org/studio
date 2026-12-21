"""Fail-closed flashing state machine, preflight gates, diffing, and atomic backups."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from nulz.flashing.types import (
    FlashAbortedError,
    FlashCapabilities,
    FlashCompareReport,
    FlashDiffRegion,
    FlashEcuIdentity,
    FlashOperation,
    FlashPolicy,
    FlashPreflightCheck,
    FlashPreflightReport,
    FlashProgress,
    FlashSessionOutcome,
    FlashState,
    FlashWriteMode,
    expected_confirmation_token,
    is_active_flash_state,
    is_point_of_no_return_state,
)
from nulz.plugins.api import FlashProvider, FlashResult
from nulz.rom.checksums import (
    ChecksumRegistry,
    ChecksumReport,
    default_checksum_registry,
    verify_checksums,
    verify_rom_definition_checksums,
)
from nulz.rom.defs import (
    RomDefinition,
    RomSupersession,
    find_supersession,
    parse_hex_bytes,
    rom_ids_compatible,
)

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


def provider_capabilities(provider: Any) -> FlashCapabilities:
    """Query optional ``provider.capabilities()`` or ``provider.capabilities`` with fail-closed defaults."""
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
                    f"erase blocks must cover [0, image_size) contiguously without gaps/overlaps "
                    f"at index {idx}: ({start:#x}, {end:#x}), expected start {expected_start:#x}"
                )
        elif start < prev_end:
            raise ValueError(
                f"erase blocks must be sorted and non-overlapping at index {idx}: "
                f"({start:#x}, {end:#x}) < {prev_end:#x}"
            )
        prev_end = end
    if require_contiguous and blocks and expected_size is not None and expected_size > 0:
        if blocks[-1][1] != expected_size:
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


def compare_rom_images(
    ecu_bytes: bytes | bytearray,
    image_bytes: bytes | bytearray,
    *,
    block_size: int = 0x10000,
    erase_blocks: tuple[tuple[int, int], ...] = (),
) -> FlashCompareReport:
    """Compare ECU readback bytes against a candidate ROM image and erase blocks."""
    ecu = bytes(ecu_bytes)
    img = bytes(image_bytes)
    norm_blocks = _validate_erase_blocks(erase_blocks) if erase_blocks else ()
    bsize = int(block_size)
    if not norm_blocks and bsize <= 0:
        raise ValueError(f"block_size must be positive, got {block_size}")
    ecu_sha = _sha256_hex(ecu)
    img_sha = _sha256_hex(img)

    if len(ecu) == len(img) and ecu == img:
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

    common_len = min(len(ecu), len(img))
    max_len = max(len(ecu), len(img))
    diff_bytes = max_len - common_len
    regions: list[FlashDiffRegion] = []
    truncated = False
    diff_blocks: set[int] = set()

    def _blk_of(off: int) -> int:
        return _block_index_for_offset(off, block_size=bsize, erase_blocks=norm_blocks)

    def _append_region(offset: int, length: int) -> None:
        nonlocal truncated
        if len(regions) < _MAX_DIFF_REGIONS:
            regions.append(
                FlashDiffRegion(
                    offset=offset,
                    length=length,
                    block_index=_blk_of(offset),
                )
            )
        else:
            truncated = True

    run_start: int | None = None
    for idx in range(common_len):
        if ecu[idx] != img[idx]:
            diff_bytes += 1
            diff_blocks.add(_blk_of(idx))
            if run_start is None:
                run_start = idx
        elif run_start is not None:
            _append_region(run_start, idx - run_start)
            run_start = None
    if max_len > common_len:
        if run_start is not None:
            _append_region(run_start, max_len - run_start)
            run_start = None
        else:
            _append_region(common_len, max_len - common_len)
        if norm_blocks:
            covered_tail = 0
            for bidx, (s, e) in enumerate(norm_blocks):
                if e > common_len and s < max_len:
                    diff_blocks.add(bidx)
                    covered_tail += min(e, max_len) - max(s, common_len)
            if covered_tail < (max_len - common_len):
                diff_blocks.add(len(norm_blocks))
        else:
            for offset in range(common_len, max_len, bsize):
                diff_blocks.add(offset // bsize)
            diff_blocks.add((max_len - 1) // bsize)
    elif run_start is not None:
        _append_region(run_start, common_len - run_start)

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


def _fsync_dir(directory: Path) -> None:
    if not hasattr(os, "O_RDONLY"):
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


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
        if exclusive:
            try:
                os.link(tmp_path, target)
            except FileExistsError:
                raise
            except OSError:
                # Fallback for filesystems without hard links: O_CREAT | O_EXCL write.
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
                        try:
                            os.close(ex_fd)
                        except OSError:
                            pass
                    target.unlink(missing_ok=True)
                    raise
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            os.replace(tmp_path, target)
        _fsync_dir(target.parent)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _check_backup_dir_writable(path: Path | str) -> tuple[bool, str]:
    """Check whether ``path`` (or its nearest existing parent) is a writable directory without mutating disk."""
    if isinstance(path, str) and not path.strip():
        return False, "Backup directory path is empty."
    try:
        resolved = Path(path).expanduser()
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
    except OSError as exc:
        return False, f"Backup directory check failed: {exc}"


def write_atomic_backup(
    rom_bytes: bytes | bytearray,
    backup_dir: Path | str,
    *,
    ecu_id: str = "",
    rom_id: str = "",
    provider_id: str = "",
    extra_meta: Mapping[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Persist an ECU readback backup atomically without overwriting existing backups and verify SHA-256 on disk.

    Returns ``(bin_path, meta_path)``. Raises ``OSError`` or ``ValueError`` if the
    image is empty, cannot be persisted, or fails read-back verification.
    """
    payload = bytes(rom_bytes)
    if not payload:
        raise ValueError("cannot write empty ROM backup")
    root = Path(backup_dir).expanduser()
    root.mkdir(parents=True, exist_ok=True)

    digest = _sha256_hex(payload)
    tag = (
        _SAFE_FILENAME_RE.sub("_", (rom_id or ecu_id or "ecu").strip())[:32].strip("._-")
        or "ecu"
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base_name = f"{tag}_{stamp}_{digest[:8]}"

    # Validate extra_meta serialization BEFORE creating any file on disk.
    extra_copy = dict(extra_meta) if extra_meta else None
    if extra_copy is not None:
        json.dumps(extra_copy)

    bin_path: Path | None = None
    meta_path: Path | None = None
    for counter in range(0, 10000):
        suffix = "" if counter == 0 else f"_{counter}"
        cand_bin = root / f"{base_name}{suffix}.bin"
        cand_meta = cand_bin.with_suffix(".meta.json")
        if (
            cand_bin.exists()
            or cand_bin.is_symlink()
            or cand_meta.exists()
            or cand_meta.is_symlink()
        ):
            continue
        try:
            _atomic_write_bytes(cand_bin, payload, exclusive=True)
        except FileExistsError:
            continue
        try:
            verified = cand_bin.read_bytes()
        except BaseException:
            cand_bin.unlink(missing_ok=True)
            raise
        if len(verified) != len(payload) or _sha256_hex(verified) != digest:
            cand_bin.unlink(missing_ok=True)
            raise OSError(f"backup verification failed for {cand_bin}")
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
        meta_bytes = (json.dumps(meta_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
        try:
            _atomic_write_bytes(cand_meta, meta_bytes, exclusive=True)
        except FileExistsError:
            cand_bin.unlink(missing_ok=True)
            continue
        except BaseException:
            cand_bin.unlink(missing_ok=True)
            raise
        bin_path = cand_bin
        meta_path = cand_meta
        break
    if bin_path is None or meta_path is None:
        raise OSError(f"could not allocate unique backup filename in {root}")
    return bin_path, meta_path


def _extract_embedded_rom_id(image: bytes, definition: RomDefinition) -> str:
    addr = definition.rom_id.internal_id_address
    # Follow RomDefinition.match_image priority: internal_id_hex first, then internal_id_string.
    if definition.rom_id.internal_id_hex:
        try:
            expected_bytes = parse_hex_bytes(
                definition.rom_id.internal_id_hex, strict_single_token=True
            )
        except ValueError:
            return ""
        expected_len = len(expected_bytes)
        if expected_len <= 0 or addr < 0 or addr + expected_len > len(image):
            return ""
        return image[addr : addr + expected_len].hex().upper()
    if definition.rom_id.internal_id_string:
        try:
            expected_len = len(definition.rom_id.internal_id_string.encode("latin-1"))
        except UnicodeEncodeError:
            return ""
        if expected_len <= 0 or addr < 0 or addr + expected_len > len(image):
            return ""
        raw = image[addr : addr + expected_len]
        try:
            return raw.decode("latin-1").strip("\x00 ")
        except Exception:
            return ""
    return ""


def _probe_ecu_identity(provider: Any, connection: Any) -> tuple[FlashEcuIdentity | None, str]:
    id_fn = getattr(provider, "identify_ecu", None)
    if callable(id_fn):
        try:
            ident = id_fn(connection)
            if isinstance(ident, FlashEcuIdentity):
                return ident, ""
        except Exception as exc:
            return None, str(exc)
    return None, ""


def _parse_finite_voltage(value: Any) -> tuple[float | None, str]:
    if value is None:
        return None, ""
    if isinstance(value, bool):
        return None, f"invalid boolean battery voltage reading: {value!r}"
    try:
        v = float(value)
    except (TypeError, ValueError) as exc:
        return None, f"non-numeric battery voltage reading {value!r}: {exc}"
    if not math.isfinite(v):
        return None, f"non-finite battery voltage reading: {value!r}"
    return v, ""


def _probe_battery_voltage(
    provider: Any,
    connection: Any,
    ecu_identity: FlashEcuIdentity | None,
) -> tuple[float | None, str]:
    last_err = ""
    if ecu_identity is not None and ecu_identity.battery_voltage is not None:
        v, err = _parse_finite_voltage(ecu_identity.battery_voltage)
        if v is not None:
            return v, ""
        if err:
            last_err = err
    candidates: list[Any] = []
    for obj in (
        provider,
        connection,
        getattr(connection, "connection", None),
        getattr(connection, "_connection", None),
    ):
        if obj is not None and all(obj is not c for c in candidates):
            candidates.append(obj)
    for obj in candidates:
        fn = getattr(obj, "read_battery_voltage", None)
        if callable(fn):
            try:
                if obj is provider:
                    takes_arg = True
                    try:
                        sig = inspect.signature(fn)
                        pos_params = [
                            p
                            for p in sig.parameters.values()
                            if p.kind
                            in (
                                inspect.Parameter.POSITIONAL_ONLY,
                                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                inspect.Parameter.VAR_POSITIONAL,
                            )
                        ]
                        takes_arg = bool(pos_params)
                    except (TypeError, ValueError):
                        takes_arg = True
                    val = fn(connection) if takes_arg else fn()
                else:
                    val = fn()
            except Exception as exc:
                last_err = str(exc)
                continue
            v, err = _parse_finite_voltage(val)
            if v is not None:
                return v, ""
            if err:
                last_err = err
    return None, last_err


def _compute_block_progress(
    done: int,
    total: int,
    blocks: Sequence[int] | None,
    caps: FlashCapabilities,
) -> tuple[int | None, int | None]:
    """Derive 1-based (block_index, block_total) from byte progress and block geometry."""
    if total <= 0:
        return None, None
    if blocks:
        blk_total = len(blocks)
        if done <= 0:
            return 0, blk_total
        if done >= total:
            return blk_total, blk_total
        if caps.erase_blocks:
            # Map byte offset within the planned block sequence onto exact erase-block boundaries.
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


def _probe_live_vbat(
    provider: Any,
    connection: Any,
    *,
    last_hw_probe: list[float],
    min_interval_s: float = 0.5,
) -> float | None:
    """Read live battery voltage without injecting bus traffic on CAN adapters.

    J2534 adapters expose a non-intrusive hardware OBD pin-16 voltmeter
    (``READ_VBATT``) that is safe to poll at any time, including mid-write.
    Other providers expose their latest observed ECU voltage via
    ``provider.last_battery_voltage``.
    """
    for obj in (
        connection,
        getattr(connection, "connection", None),
        getattr(connection, "_connection", None),
    ):
        if obj is None:
            continue
        cfg = getattr(obj, "config", None)
        if getattr(cfg, "provider_id", "") == "j2534":
            fn = getattr(obj, "read_battery_voltage", None)
            if callable(fn):
                now = time.monotonic()
                if not last_hw_probe or (now - last_hw_probe[0]) >= min_interval_s:
                    last_hw_probe[:] = [now]
                    try:
                        v, _ = _parse_finite_voltage(fn())
                        if v is not None:
                            return v
                    except Exception:
                        pass
            break
    raw_v = getattr(provider, "last_battery_voltage", None)
    if raw_v is not None:
        v, _ = _parse_finite_voltage(raw_v)
        if v is not None:
            return v
    return None


def _normalize_id_token(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", (value or "").strip().upper())


def _ids_compatible(
    left: str,
    right: str,
    *,
    part_prefixes: tuple[str, ...] = (),
) -> bool:
    return rom_ids_compatible(left, right, part_prefixes=part_prefixes)


def _definition_without_stock_prefix(definition: RomDefinition) -> RomDefinition:
    layout = definition.checksum_layout
    if layout is None or layout.build_stock_prefix is None:
        return definition
    return replace(definition, checksum_layout=replace(layout, build_stock_prefix=None))


def _parse_identity_key32(ident: FlashEcuIdentity | None) -> tuple[int | None, str]:
    if ident is None or not ident.extra:
        return None, ""
    parsed: list[tuple[str, int]] = []
    for key_name in ("key32", "key32_5fe0"):
        raw = ident.extra.get(key_name)
        if raw is None or not str(raw).strip():
            continue
        try:
            val = int(str(raw).strip(), 0)
        except ValueError as exc:
            return None, f"invalid {key_name} value {raw!r}: {exc}"
        if not (0 <= val <= 0xFFFFFFFF):
            return None, f"{key_name} value {raw!r} out of 32-bit unsigned range"
        parsed.append((key_name, val))
    if not parsed:
        return None, ""
    first_name, first_val = parsed[0]
    for other_name, other_val in parsed[1:]:
        if other_val != first_val:
            return (
                None,
                f"conflicting ECU key32 metadata: {first_name}=0x{first_val:08X} != {other_name}=0x{other_val:08X}",
            )
    return first_val, ""


def _resolve_supersession_for_target(
    supersessions: Mapping[str, RomSupersession] | None,
    ecu_rom_id: str,
    *,
    image_rom_id: str,
    rom_definition: RomDefinition | None,
    part_prefixes: tuple[str, ...] = (),
) -> RomSupersession | None:
    if not supersessions or not ecu_rom_id:
        return None
    candidates: list[str] = []
    for cand in (
        rom_definition.rom_id.xmlid if rom_definition is not None else "",
        image_rom_id,
        rom_definition.rom_id.ecu_id if rom_definition is not None else "",
    ):
        cleaned = (cand or "").strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    for target_cand in candidates:
        matched = find_supersession(
            supersessions, ecu_rom_id, target_cand, part_prefixes=part_prefixes
        )
        if matched is not None:
            return matched
    return None


def _format_supersession_detail(entry: RomSupersession) -> str:
    parts = [
        f"Declared supersession {entry.source} -> {entry.target} ({entry.kind})",
        f"splice=0x{entry.splice_offset:X}",
        f"bootloader=[0x{entry.bootloader_hash_start:X}..0x{entry.bootloader_hash_end:X}) ({len(entry.allowed_bootloader_sha256)} hash(es))",
    ]
    if entry.trim_scope:
        parts.append(f"trim_scope={entry.trim_scope}")
    if entry.tcm_pairing_note:
        parts.append(f"tcm_pairing={entry.tcm_pairing_note}")
    return "; ".join(parts) + "."


def _call_write_rom(
    provider: Any,
    connection: Any,
    image: bytes,
    *,
    confirmed: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
    reference_image: bytes | None = None,
) -> FlashResult:
    write_fn = provider.write_rom
    kwargs: dict[str, Any] = {
        "confirmed": confirmed,
        "on_progress": on_progress,
    }
    if reference_image is not None:
        try:
            sig = inspect.signature(write_fn)
            params = sig.parameters
            accepts_ref = "reference_image" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_ref = False
        if accepts_ref:
            kwargs["reference_image"] = reference_image
    return write_fn(connection, image, **kwargs)


def _verify_writable_image_checksums(
    image: bytes,
    *,
    rom_definition: RomDefinition | None,
    checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None,
    checksum_registry: ChecksumRegistry | None,
    provider: Any,
    prot_end: int,
    ignore_stock_prefix: bool = False,
) -> tuple[bool, ChecksumReport | None, str]:
    """Verify checksums on writable domains (``field >= prot_end``), optionally ignoring ``build_stock_prefix``."""
    eff_prot = max(0, int(prot_end))
    eff_def = (
        _definition_without_stock_prefix(rom_definition)
        if (ignore_stock_prefix and rom_definition is not None)
        else rom_definition
    )

    def _eval_report(report: ChecksumReport) -> tuple[bool, ChecksumReport, str]:
        writable_mismatches = [d for d in report.mismatches if d.field >= eff_prot]
        ignored_low = [d for d in report.mismatches if d.field < eff_prot]
        writable_total = sum(1 for d in report.domains if d.field >= eff_prot)
        if not report.domains or writable_total <= 0:
            return (
                False,
                report,
                f"Checksum report ({report.layout_key}) verified 0 writable domains (fail-closed).",
            )
        if writable_mismatches:
            bad = ", ".join(
                f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in writable_mismatches
            )
            return False, report, f"Invalid ROM checksums: {bad}"
        if ignored_low:
            ign_str = ", ".join(
                f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in ignored_low
            )
            return (
                True,
                report,
                f"Checksums valid ({report.layout_key}, {writable_total} writable domain(s); "
                f"ignored immutable low-ROM < 0x{eff_prot:X}: {ign_str}).",
            )
        return (
            True,
            report,
            f"Checksums valid ({report.layout_key}, {len(report.domains)} domain(s)).",
        )

    if checksum_verifier is not None:
        try:
            vres = checksum_verifier(image)
        except Exception as exc:
            return False, None, f"Checksum verification error: {exc}"
        if isinstance(vres, ChecksumReport):
            return _eval_report(vres)
        if isinstance(vres, bool):
            return (
                vres,
                None,
                "Custom checksum verifier passed."
                if vres
                else "Custom checksum verifier rejected the image.",
            )
        return (
            False,
            None,
            f"Custom checksum verifier returned unexpected type {type(vres).__name__} (fail-closed).",
        )

    if eff_def is not None:
        reg = checksum_registry or default_checksum_registry()
        try:
            report = verify_rom_definition_checksums(image, eff_def, registry=reg)
            if report is None and eff_def.checksum_layout is not None:
                report = verify_checksums(image, eff_def.checksum_layout)
        except Exception as exc:
            return False, None, f"Checksum verification failed: {exc}"
        if report is None:
            return (
                False,
                None,
                f"No ChecksumProvider handles ROM definition {eff_def.rom_id.xmlid!r} (fail-closed).",
            )
        return _eval_report(report)

    prov_cs_fn = getattr(provider, "verify_image_checksums", None)
    if callable(prov_cs_fn):
        try:
            maybe_rep = prov_cs_fn(image)
        except Exception as exc:
            return False, None, f"Provider checksum verification failed: {exc}"
        if isinstance(maybe_rep, ChecksumReport):
            return _eval_report(maybe_rep)

    return (
        False,
        None,
        "Checksum verification required, but neither RomDefinition nor checksum_verifier was supplied (fail-closed).",
    )


def _call_verify_rom(
    provider: Any,
    connection: Any,
    image: bytes,
    on_progress: Callable[[int, int], None] | None = None,
) -> FlashResult:
    verify_fn = provider.verify_rom
    if on_progress is not None:
        try:
            sig = inspect.signature(verify_fn)
            params = sig.parameters
            accepts_kw = "on_progress" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_kw = False
        if accepts_kw:
            return verify_fn(connection, image, on_progress=on_progress)
    return verify_fn(connection, image)


class FlashStateMachine:
    """Fail-closed ECU flashing orchestrator independent of any UI toolkit.

    Enforces single-operation serialization, explicit operator confirmation tokens,
    mandatory preflight checks, atomic readback backups, dry-run simulation, abort
    handling, and post-write verification across all ``FlashProvider`` plugins.
    """

    def __init__(
        self,
        *,
        checksum_registry: ChecksumRegistry | None = None,
        on_state_change: Callable[[FlashState, bool], None] | None = None,
    ) -> None:
        self._checksum_registry = checksum_registry
        self._on_state_change = on_state_change
        self._op_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state: FlashState = "idle"
        self._cancel_event = threading.Event()

    @property
    def state(self) -> FlashState:
        with self._state_lock:
            return self._state

    @property
    def is_active(self) -> bool:
        return is_active_flash_state(self.state)

    @property
    def is_point_of_no_return(self) -> bool:
        return is_point_of_no_return_state(self.state)

    def abort(self) -> None:
        """Signal the active flashing operation to abort at the next safe checkpoint."""
        self._cancel_event.set()

    def _set_state(
        self,
        new_state: FlashState,
        *,
        on_progress: Callable[[FlashProgress], None] | None = None,
        bytes_done: int = 0,
        bytes_total: int = 0,
        block_index: int | None = None,
        block_total: int | None = None,
        message: str = "",
        battery_voltage: float | None = None,
    ) -> None:
        with self._state_lock:
            self._state = new_state
        if self._on_state_change is not None:
            try:
                self._on_state_change(new_state, is_active_flash_state(new_state))
            except Exception:
                pass
        if on_progress is not None:
            try:
                on_progress(
                    FlashProgress(
                        state=new_state,
                        bytes_done=bytes_done,
                        bytes_total=bytes_total,
                        block_index=block_index,
                        block_total=block_total,
                        message=message,
                        battery_voltage=battery_voltage,
                    )
                )
            except Exception:
                pass

    def _ensure_terminal_state(self) -> None:
        if is_active_flash_state(self.state):
            self._set_state("error", message="Flashing operation terminated unexpectedly.")

    def _check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise FlashAbortedError("operation cancelled by operator")

    def preflight_write(
        self,
        provider: FlashProvider,
        connection: Any,
        image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None = None,
        policy: FlashPolicy | None = None,
        confirmed: bool = False,
        confirm_token: str = "",
        operation: FlashOperation = "write",
        checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
        ecu_identity: FlashEcuIdentity | None = None,
        supersessions: Mapping[str, RomSupersession] | None = None,
        write_mode: FlashWriteMode = "block",
    ) -> FlashPreflightReport:
        """Evaluate every fail-closed preflight safety gate without touching ECU flash."""
        if not self._op_lock.acquire(blocking=False):
            img = bytes(image)
            img_sha = _sha256_hex(img) if img else ""
            return FlashPreflightReport(
                passed=False,
                operation=operation,
                checks=(
                    FlashPreflightCheck(
                        code="operation_busy",
                        passed=False,
                        blocking=True,
                        detail="Another flashing operation is already in progress.",
                    ),
                ),
                image_size=len(img),
                image_sha256=img_sha,
            )
        try:
            return self._preflight_write_unlocked(
                provider,
                connection,
                image,
                rom_definition=rom_definition,
                policy=policy,
                confirmed=confirmed,
                confirm_token=confirm_token,
                operation=operation,
                checksum_verifier=checksum_verifier,
                ecu_identity=ecu_identity,
                supersessions=supersessions,
                write_mode=write_mode,
            )
        finally:
            self._op_lock.release()

    def _preflight_write_unlocked(
        self,
        provider: FlashProvider,
        connection: Any,
        image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None = None,
        policy: FlashPolicy | None = None,
        confirmed: bool = False,
        confirm_token: str = "",
        operation: FlashOperation = "write",
        checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
        ecu_identity: FlashEcuIdentity | None = None,
        supersessions: Mapping[str, RomSupersession] | None = None,
        write_mode: FlashWriteMode = "block",
    ) -> FlashPreflightReport:
        eff_policy = policy if policy is not None else FlashPolicy()
        img = bytes(image)
        img_sha = _sha256_hex(img) if img else ""
        caps = provider_capabilities(provider)
        checks: list[FlashPreflightCheck] = []
        checksum_report: ChecksumReport | None = None
        is_recovery = operation == "recovery"
        real_write = not eff_policy.dry_run

        # 1. Image non-empty
        if img:
            checks.append(
                FlashPreflightCheck(
                    code="image_non_empty",
                    passed=True,
                    blocking=True,
                    detail=f"Image loaded ({_format_size(len(img))}, SHA-256: {img_sha[:12]}).",
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="image_non_empty",
                    passed=False,
                    blocking=True,
                    detail="Target ROM image is empty.",
                )
            )

        # 2. Provider write / recovery support & valid block geometry
        capable = caps.supports_recovery if is_recovery else caps.supports_write
        checks.append(
            FlashPreflightCheck(
                code="provider_write_capable",
                passed=capable,
                blocking=True,
                detail=(
                    f"Provider {provider.provider_id!r} supports {operation}."
                    if capable
                    else f"Provider {provider.provider_id!r} does not support {operation}."
                ),
            )
        )
        if caps.erase_blocks:
            try:
                _validate_erase_blocks(
                    caps.erase_blocks,
                    expected_size=len(img) if img else None,
                    require_contiguous=bool(img),
                )
            except ValueError as exc:
                checks.append(
                    FlashPreflightCheck(
                        code="block_size_valid",
                        passed=False,
                        blocking=True,
                        detail=f"Provider declared invalid erase_blocks geometry: {exc}",
                    )
                )
        elif caps.block_size <= 0:
            checks.append(
                FlashPreflightCheck(
                    code="block_size_valid",
                    passed=False,
                    blocking=True,
                    detail=f"Provider declared invalid erase block_size={caps.block_size}.",
                )
            )
        if (not is_recovery) and eff_policy.require_readback_backup and real_write and not caps.supports_read:
            checks.append(
                FlashPreflightCheck(
                    code="readback_capable",
                    passed=False,
                    blocking=True,
                    detail=(
                        f"Automatic readback backup is required, but provider {provider.provider_id!r} "
                        f"does not support ROM read."
                    ),
                )
            )
        if eff_policy.verify_after_write and real_write and not caps.supports_verify:
            checks.append(
                FlashPreflightCheck(
                    code="verify_capable",
                    passed=False,
                    blocking=True,
                    detail=(
                        f"Post-write verification is required, but provider {provider.provider_id!r} "
                        f"does not support ROM verify."
                    ),
                )
            )

        # 3. Read-only mode gate
        if real_write and eff_policy.read_only:
            checks.append(
                FlashPreflightCheck(
                    code="read_only_mode",
                    passed=False,
                    blocking=True,
                    detail="Read-only mode is active; disable read-only mode to allow ECU write.",
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="read_only_mode",
                    passed=True,
                    blocking=True,
                    detail=(
                        "Dry-run simulation active (no ECU flash modification)."
                        if eff_policy.dry_run
                        else "Read-only lock explicitly unlocked."
                    ),
                )
            )

        # 4. Hardware qualification gate
        if real_write and (not caps.write_hardware_qualified) and (
            not eff_policy.allow_unqualified_write
        ):
            checks.append(
                FlashPreflightCheck(
                    code="hardware_qualification",
                    passed=False,
                    blocking=True,
                    detail=(
                        f"Provider {provider.provider_id!r} write path is not yet bench hardware "
                        f"qualified (fail-closed)."
                    ),
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="hardware_qualification",
                    passed=True,
                    blocking=True,
                    detail=(
                        "Provider write path is hardware-qualified."
                        if caps.write_hardware_qualified
                        else (
                            "Dry-run allowed on non-qualified provider."
                            if eff_policy.dry_run
                            else "Bench qualification override enabled by policy."
                        )
                    ),
                )
            )

        # 5. ECU identity probe
        ident = ecu_identity
        id_err = ""
        if ident is None:
            ident, id_err = _probe_ecu_identity(provider, connection)
        if id_err:
            checks.append(
                FlashPreflightCheck(
                    code="ecu_identify",
                    passed=False,
                    blocking=not is_recovery,
                    detail=f"Failed to identify ECU: {id_err}",
                )
            )
        elif ident is not None:
            size_str = f", {_format_size(ident.rom_size)}" if ident.rom_size > 0 else ""
            v_str = f", VBAT {ident.battery_voltage:.2f} V" if ident.battery_voltage is not None else ""
            mode_str = " [LOW-ROM BOOTLOADER]" if ident.in_bootloader else ""
            checks.append(
                FlashPreflightCheck(
                    code="ecu_identify",
                    passed=True,
                    blocking=True,
                    detail=f"ECU identified: {ident.display_id} ({ident.mcu or 'unknown MCU'}{size_str}{v_str}){mode_str}.",
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="ecu_identify",
                    passed=False,
                    blocking=False,
                    detail="Provider did not report ECU identity metadata.",
                )
            )

        # 6. Image size match
        size_issues: list[str] = []
        if eff_policy.require_size_match and img:
            if ident is not None and ident.rom_size > 0 and len(img) != ident.rom_size:
                size_issues.append(
                    f"image size {len(img)} != ECU ROM size {ident.rom_size}"
                )
            if caps.expected_rom_sizes and len(img) not in caps.expected_rom_sizes:
                allowed = ", ".join(str(s) for s in caps.expected_rom_sizes)
                size_issues.append(
                    f"image size {len(img)} not in provider expected sizes ({allowed})"
                )
            if (
                rom_definition is not None
                and rom_definition.rom_id.file_size > 0
                and len(img) != rom_definition.rom_id.file_size
            ):
                size_issues.append(
                    f"image size {len(img)} != definition file_size {rom_definition.rom_id.file_size}"
                )
        if size_issues:
            checks.append(
                FlashPreflightCheck(
                    code="image_size_match",
                    passed=False,
                    blocking=True,
                    detail="; ".join(size_issues),
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="image_size_match",
                    passed=True,
                    blocking=True,
                    detail=f"Image size ({_format_size(len(img))}) matches target constraints.",
                )
            )

        # 7. ROM ID match & optional declared supersession Stage A gate (fail-closed)
        image_rom_id = ""
        def_matches_image = False
        if rom_definition is not None and img:
            def_matches_image = bool(rom_definition.match_image(img))
            embedded = _extract_embedded_rom_id(img, rom_definition)
            if def_matches_image:
                image_rom_id = embedded or rom_definition.rom_id.xmlid
            else:
                image_rom_id = embedded
        ecu_rom_id = (ident.rom_id or ident.ecu_id) if ident is not None else ""
        active_supersession: RomSupersession | None = None
        if eff_policy.require_rom_id_match or eff_policy.allow_declared_supersession:
            if rom_definition is None:
                checks.append(
                    FlashPreflightCheck(
                        code="rom_id_match",
                        passed=False,
                        blocking=True,
                        detail=(
                            "ROM ID match required, but no RomDefinition was supplied "
                            "(fail-closed; load a definition or disable require_rom_id_match)."
                        ),
                    )
                )
            elif not img or not def_matches_image:
                expected_id = (
                    rom_definition.rom_id.internal_id_string
                    or rom_definition.rom_id.internal_id_hex
                    or rom_definition.rom_id.xmlid
                )
                checks.append(
                    FlashPreflightCheck(
                        code="rom_id_match",
                        passed=False,
                        blocking=True,
                        detail=(
                            f"Target image does not match ROM definition {rom_definition.rom_id.xmlid!r} "
                            f"(expected embedded ID {expected_id!r}, found {image_rom_id!r})."
                        ),
                    )
                )
            elif (not is_recovery) and not ecu_rom_id:
                checks.append(
                    FlashPreflightCheck(
                        code="rom_id_match",
                        passed=False,
                        blocking=True,
                        detail=(
                            "ROM ID match required, but ECU did not report a ROM/ECU identifier (fail-closed)."
                        ),
                    )
                )
            elif ecu_rom_id and not (
                _ids_compatible(ecu_rom_id, image_rom_id, part_prefixes=caps.ecu_part_prefixes)
                or _ids_compatible(
                    ecu_rom_id,
                    rom_definition.rom_id.xmlid,
                    part_prefixes=caps.ecu_part_prefixes,
                )
                or (
                    bool(rom_definition.rom_id.ecu_id)
                    and _ids_compatible(
                        ecu_rom_id,
                        rom_definition.rom_id.ecu_id,
                        part_prefixes=caps.ecu_part_prefixes,
                    )
                )
            ):
                matched_sup = _resolve_supersession_for_target(
                    supersessions,
                    ecu_rom_id,
                    image_rom_id=image_rom_id,
                    rom_definition=rom_definition,
                    part_prefixes=caps.ecu_part_prefixes,
                )
                target_label = image_rom_id or rom_definition.rom_id.xmlid
                if not eff_policy.allow_declared_supersession:
                    hint = (
                        f" (declared supersession {matched_sup.source} -> {matched_sup.target} exists, "
                        f"but allow_declared_supersession is disabled)"
                        if matched_sup is not None
                        else ""
                    )
                    checks.append(
                        FlashPreflightCheck(
                            code="rom_id_match",
                            passed=False,
                            blocking=True,
                            detail=(
                                f"ECU ROM ID {ecu_rom_id!r} does not match target image "
                                f"{target_label!r}{hint}."
                            ),
                        )
                    )
                elif is_recovery:
                    checks.append(
                        FlashPreflightCheck(
                            code="rom_id_match",
                            passed=False,
                            blocking=True,
                            detail=(
                                f"ECU ROM ID {ecu_rom_id!r} does not match recovery image {target_label!r}; "
                                "ROM supersession is not permitted during recovery."
                            ),
                        )
                    )
                    checks.append(
                        FlashPreflightCheck(
                            code="rom_supersession",
                            passed=False,
                            blocking=True,
                            detail="Declared ROM supersession is forbidden during recovery operations.",
                        )
                    )
                elif matched_sup is None:
                    checks.append(
                        FlashPreflightCheck(
                            code="rom_id_match",
                            passed=False,
                            blocking=True,
                            detail=(
                                f"ECU ROM ID {ecu_rom_id!r} does not match target image "
                                f"{target_label!r}, and no declared supersession permits this transition."
                            ),
                        )
                    )
                    checks.append(
                        FlashPreflightCheck(
                            code="rom_supersession",
                            passed=False,
                            blocking=True,
                            detail=(
                                f"No declared supersession found for {ecu_rom_id!r} -> {target_label!r} (fail-closed)."
                            ),
                        )
                    )
                else:
                    sup_issues: list[str] = []
                    if ident is not None and ident.in_bootloader:
                        sup_issues.append(
                            "ECU is in low-ROM bootloader mode; ROM supersession requires normal application identity"
                        )
                    if matched_sup.flash_size <= 0:
                        sup_issues.append("supersession entry must declare positive flash_size")
                    elif len(img) != matched_sup.flash_size:
                        sup_issues.append(
                            f"image size {len(img)} != supersession flash_size {matched_sup.flash_size}"
                        )
                    if (
                        ident is not None
                        and ident.rom_size > 0
                        and matched_sup.flash_size > 0
                        and ident.rom_size != matched_sup.flash_size
                    ):
                        sup_issues.append(
                            f"ECU ROM size {ident.rom_size} != supersession flash_size {matched_sup.flash_size}"
                        )
                    if not matched_sup.allowed_bootloader_sha256:
                        sup_issues.append(
                            "supersession entry has empty allowed_bootloader_sha256 (fail-closed)"
                        )
                    if (
                        matched_sup.bootloader_hash_end <= matched_sup.bootloader_hash_start
                        or (
                            matched_sup.flash_size > 0
                            and matched_sup.bootloader_hash_end > matched_sup.flash_size
                        )
                    ):
                        sup_issues.append(
                            f"invalid bootloader hash bounds [0x{matched_sup.bootloader_hash_start:X}..0x{matched_sup.bootloader_hash_end:X})"
                        )
                    if matched_sup.splice_offset <= 0 or (
                        matched_sup.flash_size > 0
                        and matched_sup.splice_offset > matched_sup.flash_size
                    ):
                        sup_issues.append(
                            f"supersession entry requires valid positive splice_offset (got 0x{matched_sup.splice_offset:X})"
                        )
                    if (
                        matched_sup.splice_offset > 0
                        and matched_sup.bootloader_hash_end > matched_sup.splice_offset
                    ):
                        sup_issues.append(
                            f"bootloader_hash_end (0x{matched_sup.bootloader_hash_end:X}) exceeds splice_offset (0x{matched_sup.splice_offset:X})"
                        )
                    if (
                        caps.protected_prefix_bytes > 0
                        and matched_sup.splice_offset < caps.protected_prefix_bytes
                    ):
                        sup_issues.append(
                            f"supersession splice_offset (0x{matched_sup.splice_offset:X}) is smaller than provider protected_prefix_bytes (0x{caps.protected_prefix_bytes:X})"
                        )
                    if matched_sup.requires_full_write and write_mode != "full":
                        sup_issues.append(
                            f"supersession {matched_sup.source} -> {matched_sup.target} requires write_mode='full' (got {write_mode!r})"
                        )
                    if not eff_policy.require_readback_backup:
                        sup_issues.append(
                            "supersession requires require_readback_backup=True for Stage B bootloader verification and prefix splice"
                        )
                    if matched_sup.required_key32:
                        actual_key32, key_err = _parse_identity_key32(ident)
                        if key_err:
                            sup_issues.append(f"invalid ECU key32 metadata: {key_err}")
                        elif actual_key32 is None:
                            sup_issues.append(
                                "ECU identity missing required 32-bit key ('key32'/'key32_5fe0') for supersession"
                            )
                        elif actual_key32 not in matched_sup.required_key32:
                            allowed_keys = ", ".join(
                                f"0x{k:08X}" for k in matched_sup.required_key32
                            )
                            sup_issues.append(
                                f"ECU key32 0x{actual_key32:08X} not in allowed supersession keys ({allowed_keys})"
                            )

                    if sup_issues:
                        checks.append(
                            FlashPreflightCheck(
                                code="rom_id_match",
                                passed=False,
                                blocking=True,
                                detail=(
                                    f"ECU ROM ID {ecu_rom_id!r} -> {target_label!r} supersession blocked by Stage A policy."
                                ),
                            )
                        )
                        checks.append(
                            FlashPreflightCheck(
                                code="rom_supersession",
                                passed=False,
                                blocking=True,
                                detail="; ".join(sup_issues),
                            )
                        )
                    else:
                        active_supersession = matched_sup
                        checks.append(
                            FlashPreflightCheck(
                                code="rom_id_match",
                                passed=True,
                                blocking=True,
                                detail=(
                                    f"ROM ID supersession authorized ({matched_sup.source} -> {matched_sup.target}; ECU {ecu_rom_id})."
                                ),
                            )
                        )
                        checks.append(
                            FlashPreflightCheck(
                                code="rom_supersession",
                                passed=True,
                                blocking=True,
                                detail=_format_supersession_detail(matched_sup),
                            )
                        )
            else:
                checks.append(
                    FlashPreflightCheck(
                        code="rom_id_match",
                        passed=True,
                        blocking=True,
                        detail=(
                            f"ROM ID match verified ({ecu_rom_id or image_rom_id or rom_definition.rom_id.xmlid})."
                        ),
                    )
                )

        # 8. Checksum verification
        if eff_policy.require_checksum:
            eff_prot_end = max(
                0,
                int(caps.protected_prefix_bytes),
                int(active_supersession.splice_offset) if active_supersession is not None else 0,
            )
            eff_cs_def = (
                _definition_without_stock_prefix(rom_definition)
                if (active_supersession is not None and rom_definition is not None)
                else rom_definition
            )
            if not img:
                checks.append(
                    FlashPreflightCheck(
                        code="checksum_valid",
                        passed=False,
                        blocking=True,
                        detail="Cannot verify checksums on an empty image.",
                    )
                )
            elif checksum_verifier is not None:
                try:
                    vres = checksum_verifier(img)
                    if isinstance(vres, ChecksumReport):
                        checksum_report = vres
                        prot_end = eff_prot_end
                        writable_mismatches = [
                            d for d in vres.mismatches if d.field >= prot_end
                        ]
                        ignored_low = [
                            d for d in vres.mismatches if d.field < prot_end
                        ]
                        writable_total = sum(1 for d in vres.domains if d.field >= prot_end)
                        ok_cs = (writable_total > 0) and (not writable_mismatches)
                        if not vres.domains or writable_total <= 0:
                            detail_cs = f"Checksum report ({vres.layout_key}) verified 0 writable domains (fail-closed)."
                        elif ok_cs and not ignored_low:
                            detail_cs = (
                                f"Checksums valid ({vres.layout_key}, {len(vres.domains)} domain(s))."
                            )
                        elif ok_cs and ignored_low:
                            ign_str = ", ".join(
                                f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in ignored_low
                            )
                            detail_cs = (
                                f"Checksums valid ({vres.layout_key}, {writable_total} writable domain(s); "
                                f"ignored immutable low-ROM < 0x{prot_end:X}: {ign_str})."
                            )
                        else:
                            detail_cs = "Checksum mismatch: " + ", ".join(
                                f"{d.key}={d.stored:#x}/{d.calculated:#x}"
                                for d in writable_mismatches
                            )
                    elif isinstance(vres, bool):
                        ok_cs = vres
                        detail_cs = (
                            "Custom checksum verifier passed."
                            if ok_cs
                            else "Custom checksum verifier rejected the image."
                        )
                    else:
                        ok_cs = False
                        detail_cs = (
                            f"Custom checksum verifier returned unexpected type "
                            f"{type(vres).__name__} (expected ChecksumReport or bool; fail-closed)."
                        )
                except Exception as exc:
                    ok_cs = False
                    detail_cs = f"Checksum verification error: {exc}"
                checks.append(
                    FlashPreflightCheck(
                        code="checksum_valid",
                        passed=ok_cs,
                        blocking=True,
                        detail=detail_cs,
                    )
                )
            elif eff_cs_def is not None:
                reg = self._checksum_registry or default_checksum_registry()
                try:
                    report = verify_rom_definition_checksums(img, eff_cs_def, registry=reg)
                    if report is None and eff_cs_def.checksum_layout is not None:
                        report = verify_checksums(img, eff_cs_def.checksum_layout)
                except Exception as exc:
                    checks.append(
                        FlashPreflightCheck(
                            code="checksum_valid",
                            passed=False,
                            blocking=True,
                            detail=f"Checksum verification failed: {exc}",
                        )
                    )
                else:
                    if report is None:
                        checks.append(
                            FlashPreflightCheck(
                                code="checksum_valid",
                                passed=False,
                                blocking=True,
                                detail=(
                                    f"No ChecksumProvider handles ROM definition "
                                    f"{eff_cs_def.rom_id.xmlid!r} (fail-closed)."
                                ),
                            )
                        )
                    elif not report.domains:
                        checksum_report = report
                        checks.append(
                            FlashPreflightCheck(
                                code="checksum_valid",
                                passed=False,
                                blocking=True,
                                detail=(
                                    f"Checksum report ({report.layout_key}) verified 0 domains (fail-closed)."
                                ),
                            )
                        )
                    else:
                        checksum_report = report
                        prot_end = eff_prot_end
                        writable_mismatches = [
                            d for d in report.mismatches if d.field >= prot_end
                        ]
                        ignored_low = [
                            d for d in report.mismatches if d.field < prot_end
                        ]
                        writable_total = sum(1 for d in report.domains if d.field >= prot_end)
                        if writable_total <= 0:
                            checks.append(
                                FlashPreflightCheck(
                                    code="checksum_valid",
                                    passed=False,
                                    blocking=True,
                                    detail=(
                                        f"Checksum report ({report.layout_key}) verified 0 writable domains (fail-closed)."
                                    ),
                                )
                            )
                        elif not writable_mismatches:
                            if ignored_low:
                                ign_str = ", ".join(
                                    f"{d.key}={d.stored:#x}/{d.calculated:#x}"
                                    for d in ignored_low
                                )
                                detail_cs = (
                                    f"Checksums valid ({report.layout_key}, {writable_total} writable domain(s); "
                                    f"ignored immutable low-ROM < 0x{prot_end:X}: {ign_str})."
                                )
                            else:
                                detail_cs = (
                                    f"Checksums valid ({report.layout_key}, "
                                    f"{len(report.domains)} domain(s))."
                                )
                            checks.append(
                                FlashPreflightCheck(
                                    code="checksum_valid",
                                    passed=True,
                                    blocking=True,
                                    detail=detail_cs,
                                )
                            )
                        else:
                            bad = ", ".join(
                                f"{d.key}={d.stored:#x}/{d.calculated:#x}"
                                for d in writable_mismatches
                            )
                            checks.append(
                                FlashPreflightCheck(
                                    code="checksum_valid",
                                    passed=False,
                                    blocking=True,
                                    detail=f"Invalid ROM checksums: {bad}",
                                )
                            )
            else:
                prov_cs_fn = getattr(provider, "verify_image_checksums", None)
                prov_cs_report: ChecksumReport | None = None
                prov_cs_err = ""
                if callable(prov_cs_fn):
                    try:
                        maybe_rep = prov_cs_fn(img)
                        if isinstance(maybe_rep, ChecksumReport):
                            prov_cs_report = maybe_rep
                    except Exception as exc:
                        prov_cs_err = str(exc)
                if prov_cs_err:
                    checks.append(
                        FlashPreflightCheck(
                            code="checksum_valid",
                            passed=False,
                            blocking=True,
                            detail=f"Provider checksum verification failed: {prov_cs_err}",
                        )
                    )
                elif prov_cs_report is not None and prov_cs_report.domains:
                    checksum_report = prov_cs_report
                    prot_end = eff_prot_end
                    writable_mismatches = [
                        d for d in prov_cs_report.mismatches if d.field >= prot_end
                    ]
                    writable_total = sum(1 for d in prov_cs_report.domains if d.field >= prot_end)
                    if writable_total <= 0:
                        checks.append(
                            FlashPreflightCheck(
                                code="checksum_valid",
                                passed=False,
                                blocking=True,
                                detail=(
                                    f"Checksum report ({prov_cs_report.layout_key}) verified 0 writable domains (fail-closed)."
                                ),
                            )
                        )
                    elif not writable_mismatches:
                        checks.append(
                            FlashPreflightCheck(
                                code="checksum_valid",
                                passed=True,
                                blocking=True,
                                detail=(
                                    f"Checksums valid ({prov_cs_report.layout_key}, "
                                    f"{writable_total} writable domain(s))."
                                ),
                            )
                        )
                    else:
                        bad = ", ".join(
                            f"{d.key}={d.stored:#x}/{d.calculated:#x}"
                            for d in writable_mismatches
                        )
                        checks.append(
                            FlashPreflightCheck(
                                code="checksum_valid",
                                passed=False,
                                blocking=True,
                                detail=f"Invalid ROM checksums: {bad}",
                            )
                        )
                else:
                    checks.append(
                        FlashPreflightCheck(
                            code="checksum_valid",
                            passed=False,
                            blocking=True,
                            detail=(
                                "Checksum verification required, but neither RomDefinition nor "
                                "checksum_verifier was supplied (fail-closed)."
                            ),
                        )
                    )

        # 9. Battery voltage check (blocking when readable & out of range or probe error on live write)
        vbatt, vbatt_err = _probe_battery_voltage(provider, connection, ident)
        if vbatt is not None:
            in_range = eff_policy.min_battery_voltage <= vbatt <= eff_policy.max_battery_voltage
            checks.append(
                FlashPreflightCheck(
                    code="battery_voltage",
                    passed=in_range,
                    blocking=True,
                    detail=(
                        f"Battery voltage {vbatt:.2f} V within "
                        f"[{eff_policy.min_battery_voltage:.1f}, {eff_policy.max_battery_voltage:.1f}] V."
                        if in_range
                        else (
                            f"Battery voltage {vbatt:.2f} V outside safe range "
                            f"[{eff_policy.min_battery_voltage:.1f}, {eff_policy.max_battery_voltage:.1f}] V."
                        )
                    ),
                )
            )
        elif vbatt_err:
            checks.append(
                FlashPreflightCheck(
                    code="battery_voltage",
                    passed=False,
                    blocking=real_write,
                    detail=f"Battery voltage probe error ({vbatt_err}); blocking live write.",
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="battery_voltage",
                    passed=False,
                    blocking=False,
                    detail="Adapter does not report battery voltage; verify stable >= 12.0 V supply.",
                )
            )

        # 10. Automatic readback backup directory check (non-mutating during preflight)
        if (not is_recovery) and eff_policy.require_readback_backup and real_write:
            if eff_policy.backup_dir is None or (
                isinstance(eff_policy.backup_dir, str) and not eff_policy.backup_dir.strip()
            ):
                checks.append(
                    FlashPreflightCheck(
                        code="backup_dir_ready",
                        passed=False,
                        blocking=True,
                        detail="Automatic readback backup is required, but backup_dir is not configured.",
                    )
                )
            else:
                ok_dir, dir_detail = _check_backup_dir_writable(eff_policy.backup_dir)
                checks.append(
                    FlashPreflightCheck(
                        code="backup_dir_ready",
                        passed=ok_dir,
                        blocking=True,
                        detail=dir_detail,
                    )
                )

        # 11. Explicit operator confirmation & optional confirmation token
        token_ecu = ident.display_id if ident is not None else (image_rom_id or "ECU")
        exp_token = expected_confirmation_token(
            token_ecu,
            img_sha,
            operation=operation,
            supersession_pair=(
                (active_supersession.source, active_supersession.target)
                if active_supersession is not None
                else None
            ),
        )
        if real_write:
            if eff_policy.require_confirmation_token:
                token_ok = bool(confirmed) and ((confirm_token or "").strip().upper() == exp_token)
                confirm_detail = (
                    f"Explicit operator confirmation verified ({exp_token})."
                    if token_ok
                    else f"Explicit operator confirmation required: set confirmed=True and token {exp_token!r}."
                )
            else:
                token_ok = bool(confirmed)
                confirm_detail = (
                    "Explicit operator confirmation verified."
                    if token_ok
                    else "Explicit operator confirmation required: set confirmed=True."
                )
            checks.append(
                FlashPreflightCheck(
                    code="operator_confirmation",
                    passed=token_ok,
                    blocking=True,
                    detail=confirm_detail,
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="operator_confirmation",
                    passed=True,
                    blocking=True,
                    detail=f"Dry-run mode (live write would require token {exp_token!r}).",
                )
            )

        passed = all(c.passed or not c.blocking for c in checks)
        return FlashPreflightReport(
            passed=passed,
            operation=operation,
            checks=tuple(checks),
            ecu_identity=ident,
            checksum_report=checksum_report,
            battery_voltage=vbatt,
            image_size=len(img),
            image_sha256=img_sha,
            image_rom_id=image_rom_id,
            expected_token=exp_token,
            supersession=active_supersession,
        )

    def read_rom(
        self,
        provider: FlashProvider,
        connection: Any,
        *,
        output_path: Path | str | None = None,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Read full ROM bytes from the ECU and optionally save atomically."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="read",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        try:
            caps = provider_capabilities(provider)
            if not caps.supports_read:
                self._set_state("error", on_progress=on_progress, message="Provider cannot read ROM.")
                return FlashSessionOutcome(
                    ok=False,
                    operation="read",
                    state="error",
                    error=f"provider {provider.provider_id!r} does not support ROM read",
                )
            self._set_state("preflight", on_progress=on_progress, message="Preparing ROM read...")
            self._check_cancelled()

            vbat_probe_ts: list[float] = []

            def _prog(done: int, total: int) -> None:
                self._check_cancelled()
                blk_idx, blk_total = _compute_block_progress(done, total, None, caps)
                self._set_state(
                    "reading",
                    on_progress=on_progress,
                    bytes_done=done,
                    bytes_total=total,
                    block_index=blk_idx,
                    block_total=blk_total,
                    message=f"Reading ECU ROM ({_format_progress_size(done)} / {_format_progress_size(total)})...",
                    battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
                )

            data = bytes(provider.read_rom(connection, on_progress=_prog))
            self._check_cancelled()
            if not data:
                raise RuntimeError("ECU returned empty ROM image")
            digest = _sha256_hex(data)
            saved_path: Path | None = None
            if output_path is not None:
                saved_path = Path(output_path).expanduser()
                _atomic_write_bytes(saved_path, data)
                if _sha256_hex(saved_path.read_bytes()) != digest:
                    saved_path.unlink(missing_ok=True)
                    raise OSError(f"saved ROM file failed SHA-256 verification: {saved_path}")
            saved_note = f", saved to {saved_path}" if saved_path is not None else ""
            final_blk_idx, final_blk_total = _compute_block_progress(len(data), len(data), None, caps)
            self._set_state(
                "complete",
                on_progress=on_progress,
                bytes_done=len(data),
                bytes_total=len(data),
                block_index=final_blk_idx,
                block_total=final_blk_total,
                message=f"ROM read complete ({_format_size(len(data))}, SHA-256: {digest[:12]}{saved_note}).",
                battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
            )
            return FlashSessionOutcome(
                ok=True,
                operation="read",
                state="complete",
                bytes_transferred=len(data),
                sha256=digest,
                rom_bytes=data,
                backup_path=saved_path,
                detail=f"Read {_format_size(len(data))} (SHA-256: {digest[:12]}{saved_note}).",
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="read",
                state="aborted",
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Read failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="read",
                state="error",
                error=str(exc),
            )
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()

    def verify_rom(
        self,
        provider: FlashProvider,
        connection: Any,
        image: bytes | bytearray,
        *,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Verify ECU flash contents against ``image`` without modifying flash."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        try:
            caps = provider_capabilities(provider)
            if not caps.supports_verify:
                self._set_state("error", on_progress=on_progress, message="Provider cannot verify ROM.")
                return FlashSessionOutcome(
                    ok=False,
                    operation="verify",
                    state="error",
                    error=f"provider {provider.provider_id!r} does not support ROM verify",
                )
            img = bytes(image)
            if not img:
                raise ValueError("cannot verify an empty image")
            self._set_state(
                "verifying",
                on_progress=on_progress,
                bytes_done=0,
                bytes_total=len(img),
                message="Verifying ECU flash against target image...",
            )
            self._check_cancelled()

            vbat_probe_ts: list[float] = []

            def _ver_prog(done: int, total: int) -> None:
                self._check_cancelled()
                blk_idx, blk_total = _compute_block_progress(done, total, None, caps)
                self._set_state(
                    "verifying",
                    on_progress=on_progress,
                    bytes_done=done,
                    bytes_total=total,
                    block_index=blk_idx,
                    block_total=blk_total,
                    message=f"Verifying ECU flash ({_format_progress_size(done)} / {_format_progress_size(total)})...",
                    battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
                )

            res: FlashResult = _call_verify_rom(provider, connection, img, _ver_prog)
            self._check_cancelled()
            digest = res.sha256 or _sha256_hex(img)
            if res.ok:
                final_blk_idx, final_blk_total = _compute_block_progress(len(img), len(img), None, caps)
                self._set_state(
                    "complete",
                    on_progress=on_progress,
                    bytes_done=res.bytes_transferred or len(img),
                    bytes_total=len(img),
                    block_index=final_blk_idx,
                    block_total=final_blk_total,
                    message=res.detail or "ECU flash matches target image.",
                    battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
                )
                return FlashSessionOutcome(
                    ok=True,
                    operation="verify",
                    state="complete",
                    bytes_transferred=res.bytes_transferred or len(img),
                    sha256=digest,
                    detail=res.detail or "ECU flash verified identical to target image.",
                )
            self._set_state(
                "error",
                on_progress=on_progress,
                message=res.detail or "ECU flash verification mismatch.",
            )
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state="error",
                bytes_transferred=res.bytes_transferred,
                sha256=digest,
                error=res.detail or "ECU flash does not match target image",
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state="aborted",
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Verify failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state="error",
                error=str(exc),
            )
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()

    def compare_rom(
        self,
        provider: FlashProvider,
        connection: Any,
        image: bytes | bytearray,
        *,
        block_size: int | None = None,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Read ECU flash and compute byte/block diff against ``image``."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="compare",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        try:
            img = bytes(image)
            if not img:
                raise ValueError("cannot compare against an empty image")
            caps = provider_capabilities(provider)
            if not caps.supports_read:
                self._set_state("error", on_progress=on_progress, message="Provider cannot read ROM.")
                return FlashSessionOutcome(
                    ok=False,
                    operation="compare",
                    state="error",
                    error=f"provider {provider.provider_id!r} does not support ROM read",
                )
            use_erase_blocks = caps.erase_blocks if block_size is None else ()
            eff_block_size = int(block_size) if block_size is not None else caps.block_size
            if use_erase_blocks:
                _validate_erase_blocks(use_erase_blocks)
            elif eff_block_size <= 0:
                raise ValueError(f"block_size must be positive, got {eff_block_size}")
            prog_caps = (
                caps
                if block_size is None
                else replace(caps, erase_blocks=(), block_size=eff_block_size)
            )
            self._set_state("preflight", on_progress=on_progress, message="Reading ECU for compare...")
            self._check_cancelled()

            vbat_probe_ts: list[float] = []

            def _prog(done: int, total: int) -> None:
                self._check_cancelled()
                blk_idx, blk_total = _compute_block_progress(done, total, None, prog_caps)
                self._set_state(
                    "verifying",
                    on_progress=on_progress,
                    bytes_done=done,
                    bytes_total=total,
                    block_index=blk_idx,
                    block_total=blk_total,
                    message=f"Reading ECU for compare ({_format_progress_size(done)} / {_format_progress_size(total)})...",
                    battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
                )

            ecu_bytes = bytes(provider.read_rom(connection, on_progress=_prog))
            self._check_cancelled()
            if not ecu_bytes:
                raise RuntimeError("ECU returned empty ROM image during compare")
            report = compare_rom_images(
                ecu_bytes,
                img,
                block_size=eff_block_size,
                erase_blocks=use_erase_blocks,
            )
            summary = (
                "ECU flash and target image are byte-identical."
                if report.identical
                else (
                    f"{report.differing_bytes} byte(s) differ across "
                    f"{len(report.differing_blocks)} erase block(s): "
                    + ", ".join(str(b) for b in report.differing_blocks)
                )
            )
            final_blk_idx, final_blk_total = _compute_block_progress(
                len(ecu_bytes), len(ecu_bytes), None, prog_caps
            )
            self._set_state(
                "complete",
                on_progress=on_progress,
                bytes_done=len(ecu_bytes),
                bytes_total=len(ecu_bytes),
                block_index=final_blk_idx,
                block_total=final_blk_total,
                message=summary,
                battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
            )
            return FlashSessionOutcome(
                ok=True,
                operation="compare",
                state="complete",
                bytes_transferred=len(ecu_bytes),
                sha256=report.ecu_sha256,
                rom_bytes=ecu_bytes,
                compare_report=report,
                detail=summary,
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="compare",
                state="aborted",
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Compare failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="compare",
                state="error",
                error=str(exc),
            )
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()

    def write_rom(
        self,
        provider: FlashProvider,
        connection: Any,
        image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None = None,
        policy: FlashPolicy | None = None,
        confirmed: bool = False,
        confirm_token: str = "",
        mode: FlashWriteMode = "block",
        checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
        ecu_identity: FlashEcuIdentity | None = None,
        reference_image: bytes | bytearray | None = None,
        supersessions: Mapping[str, RomSupersession] | None = None,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Execute a fail-closed ECU write (block or full) with mandatory preflight and backup."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="write",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        eff_policy = policy if policy is not None else FlashPolicy()
        img_sha = ""
        effective_sha = ""
        backup_path: Path | None = None
        compare_report: FlashCompareReport | None = None
        preflight: FlashPreflightReport | None = None
        past_ponr = False
        actual_blocks: tuple[int, ...] = ()
        try:
            if mode not in ("block", "full"):
                raise ValueError(f"invalid flash write mode {mode!r}; expected 'block' or 'full'")
            img = bytes(image)
            img_sha = _sha256_hex(img) if img else ""
            effective_sha = img_sha
            caps = provider_capabilities(provider)
            self._set_state("preflight", on_progress=on_progress, message="Running preflight gates...")
            self._check_cancelled()
            # On live writes never trust a stale caller-supplied ECU identity or battery voltage.
            live_ident = ecu_identity if eff_policy.dry_run else None
            preflight = self._preflight_write_unlocked(
                provider,
                connection,
                img,
                rom_definition=rom_definition,
                policy=eff_policy,
                confirmed=confirmed,
                confirm_token=confirm_token,
                operation="write",
                checksum_verifier=checksum_verifier,
                ecu_identity=live_ident,
                supersessions=supersessions,
                write_mode=mode,
            )
            if not preflight.passed:
                reasons = "; ".join(f"{c.code}: {c.detail}" for c in preflight.blocking_failures)
                self._set_state("error", on_progress=on_progress, message=f"Preflight blocked: {reasons}")
                return FlashSessionOutcome(
                    ok=False,
                    operation="write",
                    state="error",
                    dry_run=eff_policy.dry_run,
                    sha256=img_sha,
                    preflight=preflight,
                    error=f"preflight failed: {reasons}",
                )

            if caps.erase_blocks:
                _validate_erase_blocks(
                    caps.erase_blocks,
                    expected_size=len(img),
                    require_contiguous=True,
                )
            elif caps.block_size <= 0:
                raise ValueError(f"invalid provider block_size={caps.block_size}")

            # Automatic stock/readback backup before ANY erase/write, unless caller supplied a reference
            # image for diffing and automatic readback backup is disabled.
            ecu_readback: bytes | None = None
            has_supplied_ref = (
                reference_image is not None
                and len(reference_image) == len(img)
                and not eff_policy.require_readback_backup
            )
            need_readback = (
                (not eff_policy.dry_run and eff_policy.require_readback_backup)
                or (mode == "block" and not has_supplied_ref)
            )
            if has_supplied_ref and mode == "block" and not need_readback:
                ecu_readback = bytes(reference_image)
                prime_fn = getattr(provider, "prime_reference", None)
                if callable(prime_fn):
                    prime_fn(connection, ecu_readback)
                compare_report = compare_rom_images(
                    ecu_readback,
                    img,
                    block_size=caps.block_size,
                    erase_blocks=caps.erase_blocks,
                )
            elif need_readback and caps.supports_read:
                self._set_state(
                    "backup",
                    on_progress=on_progress,
                    bytes_done=0,
                    bytes_total=len(img),
                    message=(
                        "Reading ECU ROM for dry-run diff..."
                        if eff_policy.dry_run
                        else "Reading current ECU ROM for automatic backup..."
                    ),
                )
                self._check_cancelled()

                backup_vbat_ts: list[float] = []

                def _backup_prog(done: int, total: int) -> None:
                    self._check_cancelled()
                    blk_idx, blk_total = _compute_block_progress(done, total, None, caps)
                    self._set_state(
                        "backup",
                        on_progress=on_progress,
                        bytes_done=done,
                        bytes_total=total,
                        block_index=blk_idx,
                        block_total=blk_total,
                        message=(
                            f"Reading ECU ROM ({_format_progress_size(done)} / {_format_progress_size(total)})..."
                            if eff_policy.dry_run
                            else f"Backing up ECU ROM ({_format_progress_size(done)} / {_format_progress_size(total)})..."
                        ),
                        battery_voltage=_probe_live_vbat(
                            provider, connection, last_hw_probe=backup_vbat_ts
                        ),
                    )

                ecu_readback = bytes(provider.read_rom(connection, on_progress=_backup_prog))
                self._check_cancelled()
                if not ecu_readback:
                    raise RuntimeError("ECU readback backup returned empty data; aborting before erase")
                if eff_policy.require_size_match and len(ecu_readback) != len(img):
                    raise RuntimeError(
                        f"ECU readback size {len(ecu_readback)} != target image size {len(img)}; "
                        f"aborting before erase"
                    )
                # Persist backup atomically only for live writes (dry-run stays side-effect-free on disk).
                if (
                    (not eff_policy.dry_run)
                    and eff_policy.require_readback_backup
                    and eff_policy.backup_dir is not None
                ):
                    ident = preflight.ecu_identity
                    backup_path, _meta_path = write_atomic_backup(
                        ecu_readback,
                        eff_policy.backup_dir,
                        ecu_id=ident.ecu_id if ident else "",
                        rom_id=ident.rom_id if ident else preflight.image_rom_id,
                        provider_id=provider.provider_id,
                    )
            elif eff_policy.require_readback_backup and not eff_policy.dry_run:
                raise RuntimeError(
                    "automatic readback backup required, but provider cannot read ECU ROM"
                )

            # Stage B supersession gate: strictly AFTER atomic readback backup and BEFORE any erase/write.
            active_supersession = preflight.supersession
            effective_img = img
            effective_sha = img_sha
            supersession_note = ""
            if active_supersession is not None and not eff_policy.dry_run:
                if not ecu_readback or len(ecu_readback) != active_supersession.flash_size:
                    actual_sz = len(ecu_readback) if ecu_readback is not None else 0
                    err_msg = (
                        f"supersession Stage B aborted before erase: backup size {actual_sz} "
                        f"!= expected flash_size {active_supersession.flash_size}"
                    )
                    self._set_state("error", on_progress=on_progress, message=err_msg)
                    return FlashSessionOutcome(
                        ok=False,
                        operation="write",
                        state="error",
                        dry_run=False,
                        sha256=img_sha,
                        backup_path=backup_path,
                        preflight=preflight,
                        blocks_written=(),
                        ecu_corrupted_possible=False,
                        error=err_msg,
                    )
                actual_bl_sha = hashlib.sha256(
                    ecu_readback[
                        active_supersession.bootloader_hash_start : active_supersession.bootloader_hash_end
                    ]
                ).hexdigest().lower()
                if actual_bl_sha not in active_supersession.allowed_bootloader_sha256:
                    err_msg = (
                        f"supersession Stage B aborted before erase: ECU bootloader SHA-256 "
                        f"{actual_bl_sha} over [0x{active_supersession.bootloader_hash_start:X}.."
                        f"0x{active_supersession.bootloader_hash_end:X}) is not in allowed_bootloader_sha256 "
                        f"for {active_supersession.source} -> {active_supersession.target}"
                    )
                    self._set_state("error", on_progress=on_progress, message=err_msg)
                    return FlashSessionOutcome(
                        ok=False,
                        operation="write",
                        state="error",
                        dry_run=False,
                        sha256=img_sha,
                        backup_path=backup_path,
                        preflight=preflight,
                        blocks_written=(),
                        ecu_corrupted_possible=False,
                        error=err_msg,
                    )
                splice_off = active_supersession.splice_offset
                if img[:splice_off] == ecu_readback[:splice_off]:
                    effective_img = img
                    supersession_note = (
                        f"Supersession {active_supersession.source} -> {active_supersession.target}: "
                        f"pre-spliced prefix 0x0..0x{splice_off:X} verified against ECU backup."
                    )
                else:
                    effective_img = ecu_readback[:splice_off] + img[splice_off:]
                    effective_sha = _sha256_hex(effective_img)
                    if eff_policy.require_checksum:
                        cs_ok, _cs_rep, cs_detail = _verify_writable_image_checksums(
                            effective_img,
                            rom_definition=rom_definition,
                            checksum_verifier=checksum_verifier,
                            checksum_registry=self._checksum_registry,
                            provider=provider,
                            prot_end=max(int(caps.protected_prefix_bytes), splice_off),
                            ignore_stock_prefix=True,
                        )
                        if not cs_ok:
                            err_msg = (
                                f"supersession Stage B aborted before erase: post-splice checksum "
                                f"verification failed ({cs_detail})"
                            )
                            self._set_state("error", on_progress=on_progress, message=err_msg)
                            return FlashSessionOutcome(
                                ok=False,
                                operation="write",
                                state="error",
                                dry_run=False,
                                sha256=effective_sha,
                                backup_path=backup_path,
                                preflight=preflight,
                                blocks_written=(),
                                ecu_corrupted_possible=False,
                                error=err_msg,
                            )
                    supersession_note = (
                        f"Supersession {active_supersession.source} -> {active_supersession.target}: "
                        f"spliced ECU prefix 0x0..0x{splice_off:X} in memory."
                    )

            if ecu_readback is not None and compare_report is None:
                compare_report = compare_rom_images(
                    ecu_readback,
                    effective_img,
                    block_size=caps.block_size,
                    erase_blocks=caps.erase_blocks,
                )
            elif ecu_readback is not None and effective_img is not img:
                compare_report = compare_rom_images(
                    ecu_readback,
                    effective_img,
                    block_size=caps.block_size,
                    erase_blocks=caps.erase_blocks,
                )

            if compare_report is not None and compare_report.identical and not has_supplied_ref:
                self._set_state(
                    "complete",
                    on_progress=on_progress,
                    bytes_done=len(effective_img),
                    bytes_total=len(effective_img),
                    message="ECU flash already matches target image; no blocks erased or written.",
                )
                return FlashSessionOutcome(
                    ok=True,
                    operation="write",
                    state="complete",
                    dry_run=eff_policy.dry_run,
                    bytes_transferred=0,
                    sha256=effective_sha,
                    backup_path=backup_path,
                    compare_report=compare_report,
                    preflight=preflight,
                    blocks_written=(),
                    detail="ECU flash is already identical to target image (0 blocks written).",
                )

            total_blocks = _total_blocks_for_image(
                len(effective_img), block_size=caps.block_size, erase_blocks=caps.erase_blocks
            )
            def _writable_blocks(*, cal_only: bool = False) -> tuple[int, ...]:
                prot = max(0, int(caps.protected_prefix_bytes or 0))
                cal_range = caps.cal_region_range
                cal_start = cal_range[0] if cal_range is not None else prot
                cal_end = cal_range[1] if cal_range is not None else None
                if caps.erase_blocks:
                    out = []
                    for idx, (b_start, b_end) in enumerate(caps.erase_blocks):
                        if b_start < prot and b_end <= prot:
                            continue
                        if cal_only and cal_end is not None and (b_end <= cal_start or b_start >= cal_end):
                            continue
                        out.append(idx)
                    return tuple(out)
                blk_sz = max(1, int(caps.block_size or 0x1000))
                out = []
                for idx in range(total_blocks):
                    b_start = idx * blk_sz
                    b_end = min(len(effective_img), b_start + blk_sz)
                    if b_end <= prot:
                        continue
                    if cal_only and cal_end is not None and (b_end <= cal_start or b_start >= cal_end):
                        continue
                    out.append(idx)
                return tuple(out)

            write_blocks_fn = getattr(provider, "write_blocks", None)
            force_full_write = bool(
                active_supersession is not None and active_supersession.requires_full_write
            )
            use_block_write = (
                (not force_full_write)
                and mode == "block"
                and caps.supports_block_write
                and callable(write_blocks_fn)
            )
            if use_block_write and compare_report is not None and compare_report.differing_blocks:
                if ecu_readback is not None and len(ecu_readback) != len(effective_img):
                    raise RuntimeError(
                        f"cannot perform block write when ECU readback size ({len(ecu_readback)}) "
                        f"differs from target image size ({len(effective_img)}); use full write or matching image"
                    )
                if any(not (0 <= b < total_blocks) for b in compare_report.differing_blocks):
                    raise RuntimeError(
                        f"block diff contains out-of-range block index {compare_report.differing_blocks!r} "
                        f"for total_blocks={total_blocks}; aborting before erase"
                    )
                target_blocks = tuple(compare_report.differing_blocks)
                if not target_blocks:
                    raise RuntimeError(
                        "block diff yielded no valid in-range erase blocks for target image; aborting before erase"
                    )
            elif use_block_write:
                has_protected_prefix = int(caps.protected_prefix_bytes or 0) > 0
                target_blocks = _writable_blocks(cal_only=has_protected_prefix)
                if not target_blocks:
                    target_blocks = tuple(range(total_blocks))
            else:
                target_blocks = tuple(range(total_blocks))
            actual_blocks = target_blocks if use_block_write else tuple(range(total_blocks))

            self._check_cancelled()
            if eff_policy.dry_run:
                self._set_state(
                    "erasing",
                    on_progress=on_progress,
                    bytes_done=0,
                    bytes_total=len(effective_img),
                    block_index=0,
                    block_total=len(actual_blocks),
                    message=f"[DRY-RUN] Simulating erase of {len(actual_blocks)} block(s)...",
                )
                for i, blk in enumerate(actual_blocks):
                    self._check_cancelled()
                    if caps.erase_blocks and 0 <= blk < len(caps.erase_blocks):
                        b_end = min(len(effective_img), caps.erase_blocks[blk][1])
                    else:
                        b_start = blk * caps.block_size
                        b_end = min(len(effective_img), b_start + caps.block_size)
                    self._set_state(
                        "writing",
                        on_progress=on_progress,
                        bytes_done=b_end,
                        bytes_total=len(effective_img),
                        block_index=i + 1,
                        block_total=len(actual_blocks),
                        message=f"[DRY-RUN] Simulating write block {blk} ({i + 1}/{len(actual_blocks)})...",
                    )
                self._set_state(
                    "complete",
                    on_progress=on_progress,
                    bytes_done=len(effective_img),
                    bytes_total=len(effective_img),
                    block_index=len(actual_blocks),
                    block_total=len(actual_blocks),
                    message=f"[DRY-RUN] Simulation succeeded ({len(actual_blocks)} block(s)); ECU not modified.",
                )
                return FlashSessionOutcome(
                    ok=True,
                    operation="write",
                    state="complete",
                    dry_run=True,
                    bytes_transferred=0,
                    sha256=effective_sha,
                    backup_path=backup_path,
                    compare_report=compare_report,
                    preflight=preflight,
                    blocks_written=actual_blocks,
                    detail=f"Dry-run simulation passed ({len(actual_blocks)} block(s) planned).",
                )

            # Point of no return: real ECU erase & write (preflight + backup passed).
            # Never raise FlashAbortedError inside mid-write callbacks to avoid bricking the ECU.
            past_ponr = True
            self._set_state(
                "erasing",
                on_progress=on_progress,
                bytes_done=0,
                bytes_total=len(effective_img),
                block_index=0,
                block_total=len(actual_blocks),
                message=f"Erasing and programming {len(actual_blocks)} block(s) (do not interrupt)...",
            )

            vbat_probe_ts: list[float] = []

            def _write_prog(done: int, total: int) -> None:
                blk_idx, blk_total = _compute_block_progress(done, total, actual_blocks, caps)
                self._set_state(
                    "writing",
                    on_progress=on_progress,
                    bytes_done=done,
                    bytes_total=total,
                    block_index=blk_idx,
                    block_total=blk_total,
                    message=f"Programming ECU flash ({_format_progress_size(done)} / {_format_progress_size(total)})...",
                    battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
                )

            if use_block_write:
                res: FlashResult = write_blocks_fn(
                    connection,
                    effective_img,
                    actual_blocks,
                    confirmed=True,
                    on_progress=_write_prog,
                )
            else:
                res = _call_write_rom(
                    provider,
                    connection,
                    effective_img,
                    confirmed=True,
                    on_progress=_write_prog,
                    reference_image=ecu_readback if active_supersession is not None else None,
                )
            if not res.ok:
                corrupted = res.ecu_modified is not False
                self._set_state(
                    "error",
                    on_progress=on_progress,
                    message=res.detail or "ECU flash write failed.",
                )
                return FlashSessionOutcome(
                    ok=False,
                    operation="write",
                    state="error",
                    dry_run=False,
                    bytes_transferred=res.bytes_transferred,
                    sha256=res.sha256 or effective_sha,
                    backup_path=backup_path,
                    compare_report=compare_report,
                    preflight=preflight,
                    blocks_written=actual_blocks if corrupted else (),
                    ecu_corrupted_possible=corrupted,
                    error=res.detail or "ECU flash write failed",
                )

            # Post-write verification
            verified = False
            if eff_policy.verify_after_write:
                if not caps.supports_verify:
                    raise RuntimeError(
                        f"post-write verification required, but provider {provider.provider_id!r} cannot verify"
                    )
                self._set_state(
                    "verifying",
                    on_progress=on_progress,
                    bytes_done=0,
                    bytes_total=len(effective_img),
                    message="Verifying programmed ECU flash...",
                )
                def _post_write_ver_prog(d: int, t: int) -> None:
                    blk_idx, blk_total = _compute_block_progress(d, t, None, caps)
                    self._set_state(
                        "verifying",
                        on_progress=on_progress,
                        bytes_done=d,
                        bytes_total=t,
                        block_index=blk_idx,
                        block_total=blk_total,
                        message=f"Verifying programmed ECU flash ({_format_progress_size(d)} / {_format_progress_size(t)})...",
                        battery_voltage=_probe_live_vbat(
                            provider, connection, last_hw_probe=vbat_probe_ts
                        ),
                    )

                vres = _call_verify_rom(
                    provider,
                    connection,
                    effective_img,
                    _post_write_ver_prog,
                )
                if not vres.ok:
                    self._set_state(
                        "error",
                        on_progress=on_progress,
                        message=f"Post-write verification failed: {vres.detail}",
                    )
                    return FlashSessionOutcome(
                        ok=False,
                        operation="write",
                        state="error",
                        dry_run=False,
                        bytes_transferred=res.bytes_transferred,
                        sha256=effective_sha,
                        backup_path=backup_path,
                        compare_report=compare_report,
                        preflight=preflight,
                        blocks_written=actual_blocks,
                        ecu_corrupted_possible=True,
                        error=f"post-write verification failed: {vres.detail}",
                    )
                verified = True

            complete_msg = (
                f"ECU write complete and verified ({len(actual_blocks)} block(s))."
                if verified
                else (
                    res.detail
                    if caps.self_verifying_write and res.detail
                    else f"ECU write complete ({len(actual_blocks)} block(s))."
                )
            )
            detail_msg = res.detail or complete_msg
            if supersession_note:
                detail_msg = f"{detail_msg} {supersession_note}"
            self._set_state(
                "complete",
                on_progress=on_progress,
                bytes_done=len(effective_img),
                bytes_total=len(effective_img),
                block_index=len(actual_blocks),
                block_total=len(actual_blocks),
                message=complete_msg,
                battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
            )
            return FlashSessionOutcome(
                ok=True,
                operation="write",
                state="complete",
                dry_run=False,
                bytes_transferred=res.bytes_transferred or len(effective_img),
                sha256=effective_sha,
                rom_bytes=effective_img if active_supersession is not None else None,
                backup_path=backup_path,
                compare_report=compare_report,
                preflight=preflight,
                blocks_written=actual_blocks,
                detail=detail_msg,
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="write",
                state="aborted",
                dry_run=eff_policy.dry_run,
                sha256=effective_sha or img_sha,
                backup_path=backup_path,
                compare_report=compare_report,
                preflight=preflight,
                blocks_written=actual_blocks if past_ponr else (),
                ecu_corrupted_possible=past_ponr,
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Write failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="write",
                state="error",
                dry_run=eff_policy.dry_run,
                sha256=effective_sha or img_sha,
                backup_path=backup_path,
                compare_report=compare_report,
                preflight=preflight,
                blocks_written=actual_blocks if past_ponr else (),
                ecu_corrupted_possible=past_ponr,
                error=str(exc),
            )
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()

    def recover_ecu(
        self,
        provider: FlashProvider,
        connection: Any,
        backup_image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None = None,
        policy: FlashPolicy | None = None,
        confirmed: bool = False,
        confirm_token: str = "",
        checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
        ecu_identity: FlashEcuIdentity | None = None,
        reference_image: bytes | bytearray | None = None,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Recover an ECU from a verified backup image (skips readback of corrupted flash)."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="recovery",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        eff_policy = policy if policy is not None else FlashPolicy()
        img_sha = ""
        preflight: FlashPreflightReport | None = None
        past_ponr = False
        all_blocks: tuple[int, ...] = ()
        try:
            img = bytes(backup_image)
            img_sha = _sha256_hex(img) if img else ""
            caps = provider_capabilities(provider)
            self._set_state("preflight", on_progress=on_progress, message="Running recovery preflight...")
            self._check_cancelled()
            # On live recovery never trust stale cached voltage or ECU identity.
            live_ident = ecu_identity if eff_policy.dry_run else None
            preflight = self._preflight_write_unlocked(
                provider,
                connection,
                img,
                rom_definition=rom_definition,
                policy=eff_policy,
                confirmed=confirmed,
                confirm_token=confirm_token,
                operation="recovery",
                checksum_verifier=checksum_verifier,
                ecu_identity=live_ident,
            )
            if not preflight.passed:
                reasons = "; ".join(f"{c.code}: {c.detail}" for c in preflight.blocking_failures)
                self._set_state(
                    "error",
                    on_progress=on_progress,
                    message=f"Recovery preflight blocked: {reasons}",
                )
                return FlashSessionOutcome(
                    ok=False,
                    operation="recovery",
                    state="error",
                    dry_run=eff_policy.dry_run,
                    sha256=img_sha,
                    preflight=preflight,
                    error=f"recovery preflight failed: {reasons}",
                )

            if caps.erase_blocks:
                _validate_erase_blocks(
                    caps.erase_blocks,
                    expected_size=len(img),
                    require_contiguous=True,
                )
            elif caps.block_size <= 0:
                raise ValueError(f"invalid provider block_size={caps.block_size}")
            total_blocks = _total_blocks_for_image(
                len(img), block_size=caps.block_size, erase_blocks=caps.erase_blocks
            )
            all_blocks = tuple(range(total_blocks))
            self._check_cancelled()

            if eff_policy.dry_run:
                self._set_state(
                    "recovering",
                    on_progress=on_progress,
                    bytes_done=len(img),
                    bytes_total=len(img),
                    block_index=total_blocks,
                    block_total=total_blocks,
                    message=f"[DRY-RUN] Simulated full ECU recovery ({len(img)} bytes).",
                )
                self._set_state(
                    "complete",
                    on_progress=on_progress,
                    bytes_done=len(img),
                    bytes_total=len(img),
                    message="[DRY-RUN] Recovery simulation succeeded; ECU not modified.",
                )
                return FlashSessionOutcome(
                    ok=True,
                    operation="recovery",
                    state="complete",
                    dry_run=True,
                    bytes_transferred=0,
                    sha256=img_sha,
                    preflight=preflight,
                    blocks_written=all_blocks,
                    detail="Dry-run recovery simulation passed.",
                )

            past_ponr = True
            self._set_state(
                "recovering",
                on_progress=on_progress,
                bytes_done=0,
                bytes_total=len(img),
                message="Restoring backup image to ECU (do not interrupt)...",
            )

            vbat_probe_ts: list[float] = []

            def _rec_prog(done: int, total: int) -> None:
                blk_idx, blk_total = _compute_block_progress(done, total, all_blocks, caps)
                self._set_state(
                    "recovering",
                    on_progress=on_progress,
                    bytes_done=done,
                    bytes_total=total,
                    block_index=blk_idx,
                    block_total=blk_total,
                    message=f"Recovering ECU flash ({_format_progress_size(done)} / {_format_progress_size(total)})...",
                    battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
                )

            recover_fn = getattr(provider, "recover_ecu", None)
            if callable(recover_fn):
                res: FlashResult = recover_fn(
                    connection,
                    img,
                    confirmed=True,
                    on_progress=_rec_prog,
                )
            else:
                res = provider.write_rom(
                    connection,
                    img,
                    confirmed=True,
                    on_progress=_rec_prog,
                )
            if not res.ok:
                corrupted = res.ecu_modified is not False
                self._set_state(
                    "error",
                    on_progress=on_progress,
                    message=res.detail or "ECU recovery write failed.",
                )
                return FlashSessionOutcome(
                    ok=False,
                    operation="recovery",
                    state="error",
                    dry_run=False,
                    bytes_transferred=res.bytes_transferred,
                    sha256=img_sha,
                    preflight=preflight,
                    blocks_written=all_blocks if corrupted else (),
                    ecu_corrupted_possible=corrupted,
                    error=res.detail or "ECU recovery write failed",
                )

            verified = False
            if eff_policy.verify_after_write:
                if not caps.supports_verify:
                    raise RuntimeError(
                        f"post-recovery verification required, but provider {provider.provider_id!r} cannot verify"
                    )
                self._set_state(
                    "verifying",
                    on_progress=on_progress,
                    bytes_done=0,
                    bytes_total=len(img),
                    message="Verifying recovered ECU flash...",
                )
                def _post_rec_ver_prog(d: int, t: int) -> None:
                    blk_idx, blk_total = _compute_block_progress(d, t, None, caps)
                    self._set_state(
                        "verifying",
                        on_progress=on_progress,
                        bytes_done=d,
                        bytes_total=t,
                        block_index=blk_idx,
                        block_total=blk_total,
                        message=f"Verifying recovered ECU flash ({_format_progress_size(d)} / {_format_progress_size(t)})...",
                        battery_voltage=_probe_live_vbat(
                            provider, connection, last_hw_probe=vbat_probe_ts
                        ),
                    )

                vres = _call_verify_rom(
                    provider,
                    connection,
                    img,
                    _post_rec_ver_prog,
                )
                if not vres.ok:
                    self._set_state(
                        "error",
                        on_progress=on_progress,
                        message=f"Post-recovery verification failed: {vres.detail}",
                    )
                    return FlashSessionOutcome(
                        ok=False,
                        operation="recovery",
                        state="error",
                        dry_run=False,
                        bytes_transferred=res.bytes_transferred,
                        sha256=img_sha,
                        preflight=preflight,
                        blocks_written=all_blocks,
                        ecu_corrupted_possible=True,
                        error=f"post-recovery verification failed: {vres.detail}",
                    )
                verified = True

            rec_msg = (
                "ECU recovery complete and verified."
                if verified
                else (
                    res.detail
                    if caps.self_verifying_write and res.detail
                    else "ECU recovery complete."
                )
            )
            self._set_state(
                "complete",
                on_progress=on_progress,
                bytes_done=len(img),
                bytes_total=len(img),
                block_index=len(all_blocks) if all_blocks else None,
                block_total=len(all_blocks) if all_blocks else None,
                message=rec_msg,
                battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
            )
            return FlashSessionOutcome(
                ok=True,
                operation="recovery",
                state="complete",
                dry_run=False,
                bytes_transferred=res.bytes_transferred or len(img),
                sha256=img_sha,
                preflight=preflight,
                blocks_written=all_blocks,
                detail=res.detail or rec_msg,
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="recovery",
                state="aborted",
                dry_run=eff_policy.dry_run,
                sha256=img_sha,
                preflight=preflight,
                blocks_written=all_blocks if past_ponr else (),
                ecu_corrupted_possible=past_ponr,
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Recovery failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="recovery",
                state="error",
                dry_run=eff_policy.dry_run,
                sha256=img_sha,
                preflight=preflight,
                blocks_written=all_blocks if past_ponr else (),
                ecu_corrupted_possible=past_ponr,
                error=str(exc),
            )
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()


__all__ = [
    "FlashStateMachine",
    "compare_rom_images",
    "provider_capabilities",
    "write_atomic_backup",
]
