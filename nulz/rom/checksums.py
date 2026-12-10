"""SH7058/SH7059 ROM checksum verification and recalculation.

Implements the exact ``sum16`` and ``runtime32`` checksum algorithms defined by
``patches/checksum-layouts.toml`` and embedded in ``vq-rom-defs.json``, so
modified ``.bin`` images exported by the dashboard verify identically against
``patches/rom_checksums.py`` without requiring repository files at runtime.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass
from functools import reduce
from hashlib import sha256
from operator import xor
import sys

from tools.can_dashboard.rom.defs import ChecksumLayoutDef


class ChecksumError(ValueError):
    """Raised when an image or checksum layout fails verification."""


@dataclass(frozen=True)
class ChecksumDomainStatus:
    key: str
    kind: str  # "sum16" | "runtime32_sum" | "runtime32_xor"
    field: int
    stored: int
    calculated: int
    retained: bool = False

    @property
    def valid(self) -> bool:
        return self.retained or self.stored == self.calculated


@dataclass(frozen=True)
class ChecksumReport:
    layout_key: str
    domains: tuple[ChecksumDomainStatus, ...]

    @property
    def valid(self) -> bool:
        return all(domain.valid for domain in self.domains)

    @property
    def mismatches(self) -> tuple[ChecksumDomainStatus, ...]:
        return tuple(domain for domain in self.domains if not domain.valid)


def _read_u(data: bytes | bytearray, offset: int, width: int) -> int:
    if offset < 0 or offset + width > len(data):
        raise ChecksumError(
            f"checksum read [0x{offset:X}, 0x{offset + width:X}) out of bounds "
            f"for image of {len(data)} bytes"
        )
    return int.from_bytes(data[offset : offset + width], "big")


def _write_u(data: bytearray, offset: int, width: int, value: int) -> None:
    if offset < 0 or offset + width > len(data):
        raise ChecksumError(
            f"checksum write [0x{offset:X}, 0x{offset + width:X}) out of bounds "
            f"for image of {len(data)} bytes"
        )
    data[offset : offset + width] = value.to_bytes(width, "big")


def _words(
    data: bytes | bytearray,
    start: int,
    end: int,
    width: int,
    exclusions: frozenset[int],
) -> array | None:
    if not (0 <= start <= end <= len(data)) or (end - start) % width:
        return None
    buf = array("H" if width == 2 else "I")
    if buf.itemsize != width:
        return None
    buf.frombytes(memoryview(data)[start:end])
    if sys.byteorder != "big":
        buf.byteswap()
    for offset in exclusions:
        if start <= offset < end and (offset - start) % width == 0:
            buf[(offset - start) // width] = 0
    return buf


def _calc_sum16(
    data: bytes | bytearray,
    start: int,
    end: int,
    exclusions: frozenset[int] = frozenset(),
) -> int:
    buf = _words(data, start, end, 2, exclusions)
    if buf is not None:
        return sum(buf) & 0xFFFF
    total = 0
    for offset in range(start, end, 2):
        if offset not in exclusions:
            total = (total + _read_u(data, offset, 2)) & 0xFFFF
    return total


def _calc_runtime32(
    data: bytes | bytearray,
    start: int,
    end: int,
    exclusions: frozenset[int] = frozenset(),
) -> tuple[int, int]:
    buf = _words(data, start, end, 4, exclusions)
    if buf is not None:
        return reduce(xor, buf, 0), sum(buf) & 0xFFFFFFFF
    xor_val = 0
    sum_val = 0
    for offset in range(start, end, 4):
        if offset not in exclusions:
            val = _read_u(data, offset, 4)
            xor_val ^= val
            sum_val = (sum_val + val) & 0xFFFFFFFF
    return xor_val, sum_val


def _validate_image(data: bytes | bytearray, layout: ChecksumLayoutDef) -> None:
    if layout.rom_size <= 0:
        raise ChecksumError(
            f"layout {layout.key} has non-positive rom_size {layout.rom_size}"
        )
    if len(data) != layout.rom_size:
        raise ChecksumError(
            f"image size {len(data)} does not match layout {layout.key} ({layout.rom_size})"
        )
    seen_keys: set[str] = set()
    sum16_by_key: dict[str, object] = {}
    field_ranges: list[tuple[int, int, str]] = []

    def _register_field(start: int, width: int, label: str) -> None:
        end = start + width
        for other_start, other_end, other_label in field_ranges:
            if start < other_end and other_start < end:
                raise ChecksumError(
                    f"{layout.key}: checksum fields {label!r} [{start:#x}, {end:#x}) and "
                    f"{other_label!r} [{other_start:#x}, {other_end:#x}) overlap"
                )
        field_ranges.append((start, end, label))

    for domain in layout.sum16_domains:
        if domain.key in seen_keys:
            raise ChecksumError(
                f"{layout.key}: duplicate checksum domain key {domain.key!r}"
            )
        seen_keys.add(domain.key)
        sum16_by_key[domain.key] = domain
        if (
            not (0 <= domain.start < domain.end <= layout.rom_size)
            or domain.start % 2 != 0
            or domain.end % 2 != 0
        ):
            raise ChecksumError(
                f"{layout.key}: sum16 domain {domain.key!r} has invalid range "
                f"[{domain.start:#x}, {domain.end:#x})"
            )
        if not (0 <= domain.field <= layout.rom_size - 2) or domain.field % 2 != 0:
            raise ChecksumError(
                f"{layout.key}: sum16 domain {domain.key!r} field {domain.field:#x} invalid"
            )
        for ex in domain.exclusions:
            if not (0 <= ex <= layout.rom_size - 2) or ex % 2 != 0:
                raise ChecksumError(
                    f"{layout.key}: sum16 domain {domain.key!r} has invalid exclusion {ex:#x}"
                )
        _register_field(domain.field, 2, domain.key)

    for domain in layout.runtime32_domains:
        if domain.key in seen_keys:
            raise ChecksumError(
                f"{layout.key}: duplicate checksum domain key {domain.key!r}"
            )
        seen_keys.add(domain.key)
        if (
            not (0 <= domain.start < domain.end <= layout.rom_size)
            or domain.start % 4 != 0
            or domain.end % 4 != 0
        ):
            raise ChecksumError(
                f"{layout.key}: runtime32 domain {domain.key!r} has invalid range "
                f"[{domain.start:#x}, {domain.end:#x})"
            )
        if (
            not (0 <= domain.sum_field <= layout.rom_size - 4)
            or domain.sum_field % 4 != 0
            or not (0 <= domain.xor_field <= layout.rom_size - 4)
            or domain.xor_field % 4 != 0
        ):
            raise ChecksumError(
                f"{layout.key}: runtime32 domain {domain.key!r} field invalid"
            )
        for ex in domain.exclusions:
            if not (0 <= ex <= layout.rom_size - 4) or ex % 4 != 0:
                raise ChecksumError(
                    f"{layout.key}: runtime32 domain {domain.key!r} has invalid exclusion {ex:#x}"
                )
        _register_field(domain.sum_field, 4, f"{domain.key}_sum")
        _register_field(domain.xor_field, 4, f"{domain.key}_xor")

    order = layout.recalculation_order
    if len(order) != len(set(order)) or set(order) != seen_keys:
        raise ChecksumError(
            f"{layout.key}: recalculation_order {list(order)!r} must list every "
            f"checksum domain key exactly once ({sorted(seen_keys)!r})"
        )

    prefix = layout.build_stock_prefix
    if prefix is not None:
        if not (0 <= prefix.end <= layout.rom_size):
            raise ChecksumError(
                f"{layout.key}: stock prefix end {prefix.end:#x} out of bounds"
            )
        for fstart, fend, label in field_ranges:
            if fstart < prefix.end < fend:
                raise ChecksumError(
                    f"{layout.key}: stock prefix end {prefix.end:#x} splits "
                    f"checksum field {label!r} [{fstart:#x}, {fend:#x})"
                )
        if prefix.retained_sum16:
            retained = sum16_by_key.get(prefix.retained_sum16)
            if retained is None:
                raise ChecksumError(
                    f"{layout.key}: retained_sum16 {prefix.retained_sum16!r} is not a sum16 domain"
                )
            if retained.field + 2 > prefix.end:  # type: ignore[attr-defined]
                raise ChecksumError(
                    f"{layout.key}: retained_sum16 {prefix.retained_sum16!r} field "
                    f"{retained.field:#x} lies outside stock prefix [0, {prefix.end:#x})"  # type: ignore[attr-defined]
                )
        digest = sha256(bytes(data[: prefix.end])).hexdigest()
        if digest != prefix.sha256:
            raise ChecksumError(
                f"{layout.key}: stock prefix below {prefix.end:#x} differs"
            )


def verify_checksums(
    image: bytes | bytearray, layout: ChecksumLayoutDef
) -> ChecksumReport:
    """Verify every checksum domain of ``image`` without mutating it."""
    _validate_image(image, layout)
    retained_key = (
        layout.build_stock_prefix.retained_sum16
        if layout.build_stock_prefix is not None
        else None
    )
    statuses: list[ChecksumDomainStatus] = []
    for domain in layout.sum16_domains:
        stored = _read_u(image, domain.field, 2)
        calculated = _calc_sum16(image, domain.start, domain.end, domain.exclusions)
        statuses.append(
            ChecksumDomainStatus(
                key=domain.key,
                kind="sum16",
                field=domain.field,
                stored=stored,
                calculated=calculated,
                retained=(domain.key == retained_key),
            )
        )
    for domain in layout.runtime32_domains:
        stored_sum = _read_u(image, domain.sum_field, 4)
        stored_xor = _read_u(image, domain.xor_field, 4)
        calc_xor, calc_sum = _calc_runtime32(
            image, domain.start, domain.end, domain.exclusions
        )
        statuses.append(
            ChecksumDomainStatus(
                key=f"{domain.key}_sum",
                kind="runtime32_sum",
                field=domain.sum_field,
                stored=stored_sum,
                calculated=calc_sum,
            )
        )
        statuses.append(
            ChecksumDomainStatus(
                key=f"{domain.key}_xor",
                kind="runtime32_xor",
                field=domain.xor_field,
                stored=stored_xor,
                calculated=calc_xor,
            )
        )
    return ChecksumReport(layout_key=layout.key, domains=tuple(statuses))


def recalculate_checksums(
    image: bytes | bytearray, layout: ChecksumLayoutDef
) -> bytes:
    """Recalculate all checksum domains in dependency order and verify the result."""
    data = bytearray(image)
    _validate_image(data, layout)
    prefix_end = (
        layout.build_stock_prefix.end
        if layout.build_stock_prefix is not None
        else 0
    )
    sum16_by_key = {domain.key: domain for domain in layout.sum16_domains}
    runtime32_by_key = {domain.key: domain for domain in layout.runtime32_domains}

    for key in layout.recalculation_order:
        if key in sum16_by_key:
            domain = sum16_by_key[key]
            if domain.field < prefix_end:
                continue
            value = _calc_sum16(data, domain.start, domain.end, domain.exclusions)
            _write_u(data, domain.field, 2, value)
        elif key in runtime32_by_key:
            domain = runtime32_by_key[key]
            xor_val, sum_val = _calc_runtime32(
                data, domain.start, domain.end, domain.exclusions
            )
            if domain.sum_field >= prefix_end:
                _write_u(data, domain.sum_field, 4, sum_val)
            if domain.xor_field >= prefix_end:
                _write_u(data, domain.xor_field, 4, xor_val)
        else:
            raise ChecksumError(f"unknown domain {key!r} in recalculation_order")

    result = bytes(data)
    report = verify_checksums(result, layout)
    if not report.valid:
        bad = ", ".join(
            f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in report.mismatches
        )
        raise ChecksumError(f"recalculated {layout.key} failed verification: {bad}")
    return result
