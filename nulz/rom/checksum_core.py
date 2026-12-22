"""Core checksum data models, generic sum16/runtime32 helpers, and provider registry."""

from __future__ import annotations

import sys
from array import array
from dataclasses import dataclass
from functools import reduce
from hashlib import sha256
from operator import xor
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.rom.models import ChecksumLayoutDef, RomDefinition, Sum16DomainDef, XmlChecksumDef

DomainSpec = tuple[str, tuple[tuple[int, int], ...], int, int, frozenset[int], int]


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
    provider_id: str = ""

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
    digest = sha256(bytes(data[: prefix.end])).hexdigest()
    if digest != prefix.sha256:
        raise ChecksumError(f"{layout.key}: stock prefix below {prefix.end:#x} differs")


def _validate_image(data: bytes | bytearray, layout: ChecksumLayoutDef) -> None:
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
    _validate_stock_prefix(data, layout, field_ranges, sum16_by_key)


def verify_checksums(image: bytes | bytearray, layout: ChecksumLayoutDef) -> ChecksumReport:
    """Verify every checksum domain of ``image`` without mutating it."""
    _validate_image(image, layout)
    retained_key = (
        layout.build_stock_prefix.retained_sum16 if layout.build_stock_prefix is not None else None
    )
    statuses: list[ChecksumDomainStatus] = [
        ChecksumDomainStatus(
            key=domain.key,
            kind="sum16",
            field=domain.field,
            stored=_read_u(image, domain.field, 2),
            calculated=_calc_sum16(image, domain.start, domain.end, domain.exclusions),
            retained=(domain.key == retained_key),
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


def recalculate_checksums(image: bytes | bytearray, layout: ChecksumLayoutDef) -> bytes:
    """Recalculate all checksum domains in dependency order and verify the result."""
    data = bytearray(image)
    _validate_image(data, layout)
    prefix_end = layout.build_stock_prefix.end if layout.build_stock_prefix is not None else 0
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
            xor_val, sum_val = _calc_runtime32(data, domain.start, domain.end, domain.exclusions)
            if domain.sum_field >= prefix_end:
                _write_u(data, domain.sum_field, 4, sum_val)
            if domain.xor_field >= prefix_end:
                _write_u(data, domain.xor_field, 4, xor_val)
        else:
            raise ChecksumError(f"unknown domain {key!r} in recalculation_order")

    result = bytes(data)
    report = verify_checksums(result, layout)
    if not report.valid:
        bad = ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in report.mismatches)
        raise ChecksumError(f"recalculated {layout.key} failed verification: {bad}")
    return result


@runtime_checkable
class ChecksumProvider(Protocol):
    """Protocol implemented by every pluggable ECU checksum backend."""

    provider_id: str
    display_name: str
    aliases: tuple[str, ...]

    def can_handle(self, definition: RomDefinition) -> bool: ...

    def verify(self, image: bytes | bytearray, definition: RomDefinition) -> ChecksumReport: ...

    def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes: ...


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


class ChecksumRegistry:
    """Ordered registry of pluggable ``ChecksumProvider`` backends."""

    def __init__(self, providers: tuple[ChecksumProvider, ...] = ()) -> None:
        self._providers: list[ChecksumProvider] = list(providers)

    def register(self, provider: ChecksumProvider, *, replace: bool = True) -> None:
        for idx, existing in enumerate(self._providers):
            if existing.provider_id == provider.provider_id:
                if not replace:
                    raise ValueError(
                        f"checksum provider {provider.provider_id!r} already registered"
                    )
                self._providers[idx] = provider
                return
        self._providers.append(provider)

    def unregister(self, provider_id: str) -> None:
        self._providers = [p for p in self._providers if p.provider_id != provider_id]

    def providers(self) -> tuple[ChecksumProvider, ...]:
        return tuple(self._providers)

    def resolve(self, definition: RomDefinition) -> ChecksumProvider | None:
        for provider in self._providers:
            if provider.can_handle(definition):
                return provider
        return None
