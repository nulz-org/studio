"""Core checksum data models, generic sum16/runtime32 helpers, and provider registry."""

from __future__ import annotations

import sys
from array import array
from functools import reduce
from hashlib import sha256
from operator import xor
from typing import TYPE_CHECKING

from nulz_studio_sdk.rom import (
    ChecksumDomainStatus,
    ChecksumError,
    ChecksumProvider,  # noqa: F401
    ChecksumRegistry,  # noqa: F401
    ChecksumReport,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.rom.models import ChecksumLayoutDef, Sum16DomainDef, XmlChecksumDef

DomainSpec = tuple[str, tuple[tuple[int, int], ...], int, int, frozenset[int], int]

DEFAULT_LOW_ROM_PROTECTED_END = 0x008200
_LOW_ROM_PROTECTED_SUM16_KEYS = frozenset({"boot_sum16", "vector_sum16"})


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
) -> array[int] | None:
    if not (0 <= start <= end <= len(data)) or (end - start) % width:
        return None
    buf: array[int] = array("H" if width == 2 else "I")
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
        return int(reduce(xor, buf, 0)), sum(buf) & 0xFFFFFFFF
    xor_val = 0
    sum_val = 0
    for offset in range(start, end, 4):
        if offset not in exclusions:
            val = _read_u(data, offset, 4)
            xor_val ^= val
            sum_val = (sum_val + val) & 0xFFFFFFFF
    return xor_val, sum_val


def _register_field_range(
    field_ranges: list[tuple[int, int, str]],
    layout_key: str,
    start: int,
    width: int,
    label: str,
) -> None:
    end = start + width
    for other_start, other_end, other_label in field_ranges:
        if start < other_end and other_start < end:
            raise ChecksumError(
                f"{layout_key}: checksum fields {label!r} [{start:#x}, {end:#x}) and "
                f"{other_label!r} [{other_start:#x}, {other_end:#x}) overlap"
            )
    field_ranges.append((start, end, label))


def _validate_sum16_domains(
    layout: ChecksumLayoutDef,
    seen_keys: set[str],
    field_ranges: list[tuple[int, int, str]],
) -> dict[str, Sum16DomainDef]:
    sum16_by_key: dict[str, Sum16DomainDef] = {}
    for domain in layout.sum16_domains:
        if domain.key in seen_keys:
            raise ChecksumError(f"{layout.key}: duplicate checksum domain key {domain.key!r}")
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
        _register_field_range(field_ranges, layout.key, domain.field, 2, domain.key)
    return sum16_by_key


def _validate_runtime32_domains(
    layout: ChecksumLayoutDef,
    seen_keys: set[str],
    field_ranges: list[tuple[int, int, str]],
) -> None:
    for domain in layout.runtime32_domains:
        if domain.key in seen_keys:
            raise ChecksumError(f"{layout.key}: duplicate checksum domain key {domain.key!r}")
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
            raise ChecksumError(f"{layout.key}: runtime32 domain {domain.key!r} field invalid")
        for ex in domain.exclusions:
            if not (0 <= ex <= layout.rom_size - 4) or ex % 4 != 0:
                raise ChecksumError(
                    f"{layout.key}: runtime32 domain {domain.key!r} has invalid exclusion {ex:#x}"
                )
        _register_field_range(field_ranges, layout.key, domain.sum_field, 4, f"{domain.key}_sum")
        _register_field_range(field_ranges, layout.key, domain.xor_field, 4, f"{domain.key}_xor")


def _validate_stock_prefix(
    data: bytes | bytearray,
    layout: ChecksumLayoutDef,
    field_ranges: Sequence[tuple[int, int, str]],
    sum16_by_key: dict[str, Sum16DomainDef],
    *,
    strict_stock_prefix: bool = False,
) -> None:
    prefix = layout.build_stock_prefix
    if prefix is None:
        return
    if not (0 <= prefix.end <= layout.rom_size):
        raise ChecksumError(f"{layout.key}: stock prefix end {prefix.end:#x} out of bounds")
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
        if retained.field + 2 > prefix.end:
            raise ChecksumError(
                f"{layout.key}: retained_sum16 {prefix.retained_sum16!r} field "
                f"{retained.field:#x} lies outside stock prefix [0, {prefix.end:#x})"
            )
    if strict_stock_prefix:
        digest = sha256(bytes(data[: prefix.end])).hexdigest()
        if digest != prefix.sha256:
            raise ChecksumError(f"{layout.key}: stock prefix below {prefix.end:#x} differs")


def _validate_image(
    data: bytes | bytearray,
    layout: ChecksumLayoutDef,
    *,
    strict_stock_prefix: bool = False,
) -> None:
    if layout.rom_size <= 0:
        raise ChecksumError(f"layout {layout.key} has non-positive rom_size {layout.rom_size}")
    if len(data) != layout.rom_size:
        raise ChecksumError(
            f"image size {len(data)} does not match layout {layout.key} ({layout.rom_size})"
        )
    seen_keys: set[str] = set()
    field_ranges: list[tuple[int, int, str]] = []
    sum16_by_key = _validate_sum16_domains(layout, seen_keys, field_ranges)
    _validate_runtime32_domains(layout, seen_keys, field_ranges)

    order = layout.recalculation_order
    if len(order) != len(set(order)) or set(order) != seen_keys:
        raise ChecksumError(
            f"{layout.key}: recalculation_order {list(order)!r} must list every "
            f"checksum domain key exactly once ({sorted(seen_keys)!r})"
        )
    _validate_stock_prefix(
        data,
        layout,
        field_ranges,
        sum16_by_key,
        strict_stock_prefix=strict_stock_prefix,
    )


def _protected_prefix_end(layout: ChecksumLayoutDef) -> int:
    """Return the protected low-ROM boundary for ``layout``.

    Uses ``layout.build_stock_prefix.end`` when declared; otherwise falls back to
    ``DEFAULT_LOW_ROM_PROTECTED_END`` (``0x8200``) for layouts that declare
    low-ROM ``boot_sum16`` / ``vector_sum16`` domains inside ``[0, 0x8200)``,
    clamped so non-protected domains placed below ``0x8200`` remain writable
    while protected ``boot_sum16`` / ``vector_sum16`` fields stay untouched.
    """
    if layout.build_stock_prefix is not None:
        return layout.build_stock_prefix.end
    if layout.rom_size < DEFAULT_LOW_ROM_PROTECTED_END:
        return 0
    protected_ends = [
        domain.field + 2
        for domain in layout.sum16_domains
        if domain.key in _LOW_ROM_PROTECTED_SUM16_KEYS
        and domain.field + 2 <= DEFAULT_LOW_ROM_PROTECTED_END
    ]
    if not protected_ends:
        return 0
    other_fields = [
        domain.field
        for domain in layout.sum16_domains
        if domain.key not in _LOW_ROM_PROTECTED_SUM16_KEYS
        and domain.field < DEFAULT_LOW_ROM_PROTECTED_END
    ]
    for rdomain in layout.runtime32_domains:
        if rdomain.sum_field < DEFAULT_LOW_ROM_PROTECTED_END:
            other_fields.append(rdomain.sum_field)
        if rdomain.xor_field < DEFAULT_LOW_ROM_PROTECTED_END:
            other_fields.append(rdomain.xor_field)
    if not other_fields:
        return DEFAULT_LOW_ROM_PROTECTED_END
    return max(*protected_ends, min(other_fields))


def _is_unrewritable_vector_sum16(
    domain: Sum16DomainDef,
    layout: ChecksumLayoutDef,
) -> bool:
    """Return True for a ``vector_sum16`` domain stored inside the protected low-ROM prefix."""
    prefix_end = _protected_prefix_end(layout)
    return domain.key == "vector_sum16" and domain.field + 2 <= prefix_end


def _declared_retained_sum16(
    image: bytes | bytearray,
    layout: ChecksumLayoutDef,
    *,
    strict_stock_prefix: bool,
    retain_unrewritable_vector: bool,
) -> str | None:
    """Return a non-boot ``build_stock_prefix.retained_sum16`` key when its prefix is verified."""
    prefix = layout.build_stock_prefix
    if prefix is None or not prefix.retained_sum16 or prefix.retained_sum16 == "boot_sum16":
        return None
    if strict_stock_prefix:
        return prefix.retained_sum16
    if not retain_unrewritable_vector or prefix.retained_sum16 == "vector_sum16":
        return None
    if sha256(bytes(image[: prefix.end])).hexdigest() == prefix.sha256:
        return prefix.retained_sum16
    return None


def verify_checksums(
    image: bytes | bytearray,
    layout: ChecksumLayoutDef,
    *,
    strict_stock_prefix: bool = False,
    retain_unrewritable_vector: bool = True,
) -> ChecksumReport:
    """Verify every checksum domain of ``image`` without mutating it.

    Verification is prefix-free by default: ``boot_sum16`` and all writable
    domains are strictly verified while unrewritable low-ROM ``vector_sum16``
    domains are retained without requiring a per-ROM ``build_stock_prefix``
    SHA-256 match. Generic non-boot ``build_stock_prefix.retained_sum16``
    domains remain retained when the image matches ``prefix.sha256``. Pass
    ``strict_stock_prefix=True`` to require the pinned ``[:prefix.end]``
    SHA-256 digest, or ``retain_unrewritable_vector=False`` for raw
    mathematical domain auditing.
    """
    _validate_image(image, layout, strict_stock_prefix=strict_stock_prefix)
    declared_retained_key = _declared_retained_sum16(
        image,
        layout,
        strict_stock_prefix=strict_stock_prefix,
        retain_unrewritable_vector=retain_unrewritable_vector,
    )
    statuses: list[ChecksumDomainStatus] = [
        ChecksumDomainStatus(
            key=domain.key,
            kind="sum16",
            field=domain.field,
            stored=_read_u(image, domain.field, 2),
            calculated=_calc_sum16(image, domain.start, domain.end, domain.exclusions),
            retained=(
                (retain_unrewritable_vector and _is_unrewritable_vector_sum16(domain, layout))
                or (declared_retained_key is not None and domain.key == declared_retained_key)
            ),
        )
        for domain in layout.sum16_domains
    ]
    for domain in layout.runtime32_domains:
        stored_sum = _read_u(image, domain.sum_field, 4)
        stored_xor = _read_u(image, domain.xor_field, 4)
        calc_xor, calc_sum = _calc_runtime32(image, domain.start, domain.end, domain.exclusions)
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
    image: bytes | bytearray,
    layout: ChecksumLayoutDef,
    *,
    strict_stock_prefix: bool = False,
    rewrite_low_rom: bool = False,
    protected_prefix_end: int = 0,
) -> bytes:
    """Recalculate writable checksum domains in dependency order and verify the result.

    Recalculation is prefix-free by default: bytes below the protected prefix
    boundary (``layout.build_stock_prefix.end`` or ``0x8200`` for low-ROM
    ``boot_sum16`` / ``vector_sum16`` layouts, extended by ``protected_prefix_end``
    when supplied by a flasher) remain untouched while ``boot_sum16`` stays
    strictly verified and unrewritable ``vector_sum16`` is retained. When
    ``protected_prefix_end > 0`` and ``rewrite_low_rom`` is False, final
    verification enforces writable domains with ``field >= protected_prefix_end``
    (matching flasher checksum auditing) and fails closed if none exist. Pass
    ``strict_stock_prefix=True`` to enforce the pinned stock prefix digest, or
    ``rewrite_low_rom=True`` for full-image closure across low-ROM fields.
    """
    data = bytearray(image)
    _validate_image(data, layout, strict_stock_prefix=strict_stock_prefix)
    eff_prot = 0 if rewrite_low_rom else max(0, int(protected_prefix_end))
    prefix_end = 0 if rewrite_low_rom else max(_protected_prefix_end(layout), eff_prot)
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
            write_sum = domain.sum_field >= prefix_end
            write_xor = domain.xor_field >= prefix_end
            if not write_sum and not write_xor:
                continue
            xor_val, sum_val = _calc_runtime32(data, domain.start, domain.end, domain.exclusions)
            if write_sum:
                _write_u(data, domain.sum_field, 4, sum_val)
            if write_xor:
                _write_u(data, domain.xor_field, 4, xor_val)
        else:
            raise ChecksumError(f"unknown domain {key!r} in recalculation_order")

    result = bytes(data)
    report = verify_checksums(
        result,
        layout,
        strict_stock_prefix=strict_stock_prefix,
        retain_unrewritable_vector=not rewrite_low_rom,
    )
    if eff_prot > 0 and not any(d.field >= eff_prot for d in report.domains):
        raise ChecksumError(
            f"recalculated {layout.key} has 0 writable checksum domains >= {eff_prot:#x}"
        )
    bad_domains = [d for d in report.mismatches if d.field >= eff_prot]
    if bad_domains:
        bad = ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in bad_domains)
        raise ChecksumError(f"recalculated {layout.key} failed verification: {bad}")
    return result


def _normalize_xml_end(start: int, end: int, width: int, img_len: int) -> int:
    """Resolve RomRaider XML inclusive/half-open ``end`` into an exclusive aligned end."""
    if start < 0 or end < start or start % width != 0:
        raise ChecksumError(f"invalid checksum range [{start:#x}, {end:#x}] for width {width}")
    if (end - start) > 0 and (end - start) % width == 0 and end <= img_len:
        return end
    if (end - start + 1) % width == 0 and (end + 1) <= img_len:
        return end + 1
    if width == 4 and (end - start + 2) % 4 == 0 and (end + 2) <= img_len:
        # Some XML ranges record the last 16-bit halfword address (end_excl - 2).
        return end + 2
    raise ChecksumError(
        f"checksum range [{start:#x}, {end:#x}] is misaligned or out of bounds "
        f"for width {width} and image size {img_len}"
    )


def _xml_extra_map(cs: XmlChecksumDef) -> dict[str, str]:
    return {k.strip().lower(): v.strip() for k, v in cs.extra}


def _parse_opt_hex_int(raw: str | None) -> int | None:
    if raw is None or not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        return int(s, 0) if s.lower().startswith("0x") else int(s, 16)
    except ValueError:
        return None


def _check_non_overlapping_fields(layout_label: str, domains: Sequence[DomainSpec]) -> None:
    occupied: list[tuple[int, int, str]] = []
    for key, fields, _start, _end_excl, _excl, _ww in domains:
        for f_addr, f_width in fields:
            f_end = f_addr + f_width
            for prev_start, prev_end, prev_key in occupied:
                if f_addr < prev_end and prev_start < f_end:
                    raise ChecksumError(
                        f"{layout_label}: overlapping checksum fields between "
                        f"{prev_key} ({prev_start:#x}..{prev_end:#x}) and "
                        f"{key} ({f_addr:#x}..{f_end:#x})"
                    )
            occupied.append((f_addr, f_end, key))


def _field_hits_domain(field: tuple[int, int], domain: DomainSpec) -> bool:
    f_addr, f_width = field
    _key, _fields, start, end_excl, excluded, word_width = domain
    f_end = f_addr + f_width
    if f_end <= start or f_addr >= end_excl:
        return False
    first_word = start + ((max(f_addr, start) - start) // word_width) * word_width
    last_byte = min(f_end, end_excl)
    pos = first_word
    while pos < last_byte:
        if pos not in excluded:
            return True
        pos += word_width
    return False


def _order_and_validate_domains(
    layout_label: str,
    domains: Sequence[DomainSpec],
) -> list[int]:
    """Validate non-overlapping storage fields and topologically order checksum domains.

    Each domain tuple is ``(key, fields, start, end_excl, excluded, word_width)`` where
    ``fields`` is a tuple of ``(addr, width)`` byte ranges written by that domain.
    If domain ``i`` writes any byte inside domain ``j``'s non-excluded coverage
    (``i != j``), domain ``i`` must be computed before domain ``j``.
    """
    _check_non_overlapping_fields(layout_label, domains)

    n = len(domains)
    if n <= 1:
        return list(range(n))

    deps: list[set[int]] = [set() for _ in range(n)]  # j depends on i -> i before j
    rev: list[set[int]] = [set() for _ in range(n)]
    for i in range(n):
        fields_i = domains[i][1]
        for j in range(n):
            if i != j and any(_field_hits_domain(field, domains[j]) for field in fields_i):
                deps[j].add(i)
                rev[i].add(j)

    # Kahn's topological sort with deterministic narrowest-range tie-breaker.
    in_deg = [len(deps[i]) for i in range(n)]

    def _tie_key(idx: int) -> tuple[int, int, int]:
        return (domains[idx][3] - domains[idx][2], domains[idx][2], idx)

    ready = sorted([i for i in range(n) if in_deg[i] == 0], key=_tie_key)
    order: list[int] = []
    while ready:
        cur = ready.pop(0)
        order.append(cur)
        for nxt in rev[cur]:
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                ready.append(nxt)
        ready.sort(key=_tie_key)
    if len(order) != n:
        stuck = ", ".join(domains[i][0] for i in range(n) if in_deg[i] > 0)
        raise ChecksumError(f"{layout_label}: cyclic checksum domain dependency involving {stuck}")
    return order
