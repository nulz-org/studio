"""Pluggable ROM checksum verification and recalculation.

Provides the canonical ``ChecksumProvider`` protocol and ``ChecksumRegistry``
covering:
- ``hitachi-sh705x``: exact ``sum16`` and ``runtime32`` layouts embedded in
  ``vq-rom-defs.json`` (matching ``patches/rom_checksums.py``).
- ``nissan-std`` / ``nissan-alt`` / ``nissan-alt2``: RomRaider XML Nissan
  Hitachi SH7055/SH7058 32-bit sum/XOR checksums.
- ``subaru-32bit-denso``: Subaru 32-bit Denso ``0x5AA5A55A`` checksum regions
  and in-ROM descriptor tables.
- ``subaru-16bit``: Subaru 16-bit ``0x5AA5`` checksum regions.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass
from functools import reduce
from hashlib import sha256
from operator import xor
import sys
from typing import Protocol, runtime_checkable

from tools.can_dashboard.rom.defs import ChecksumLayoutDef, RomDefinition, XmlChecksumDef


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
    provider_id: str = "hitachi-sh705x"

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


# ---------------------------------------------------------------------------
# Pluggable ChecksumProvider architecture (#243)
# ---------------------------------------------------------------------------

SUBARU_32BIT_MAGIC = 0x5AA5A55A
SUBARU_16BIT_MAGIC = 0x5AA5


@runtime_checkable
class ChecksumProvider(Protocol):
    """Protocol implemented by every pluggable ECU checksum backend."""

    provider_id: str
    display_name: str
    aliases: tuple[str, ...]

    def can_handle(self, definition: RomDefinition) -> bool:
        ...

    def verify(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> ChecksumReport:
        ...

    def recalculate(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> bytes:
        ...


def _normalize_xml_end(start: int, end: int, width: int, img_len: int) -> int:
    """Resolve RomRaider XML inclusive/half-open ``end`` into an exclusive aligned end."""
    if start < 0 or end < start or start % width != 0:
        raise ChecksumError(
            f"invalid checksum range [{start:#x}, {end:#x}] for width {width}"
        )
    if (end - start) > 0 and (end - start) % width == 0 and end <= img_len:
        return end
    if (end - start + 1) % width == 0 and (end + 1) <= img_len:
        return end + 1
    if width == 4 and (end - start + 2) % 4 == 0 and (end + 2) <= img_len:
        # Hitachi SH705x alt XML ranges record the last 16-bit halfword address (end_excl - 2).
        return end + 2
    raise ChecksumError(
        f"checksum range [{start:#x}, {end:#x}] is misaligned or out of bounds "
        f"for width {width} and image size {img_len}"
    )


def _xml_extra_map(cs: XmlChecksumDef) -> dict[str, str]:
    return {k.strip().lower(): v.strip() for k, v in cs.extra}


def _parse_opt_hex_int(raw: str | None) -> int | None:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        return int(s, 0) if s.lower().startswith("0x") else int(s, 16)
    except ValueError:
        return None


class HitachiSh705xChecksumProvider:
    """Authoritative Hitachi SH7058/SH7059 sum16 + runtime32 checksum provider."""

    provider_id: str = "hitachi-sh705x"
    display_name: str = "Hitachi SH705x (sum16 + runtime32)"
    aliases: tuple[str, ...] = ("hitachi-sh705x", "hitachi-sh7058", "hitachi-sh7059", "sh705x")

    def can_handle(self, definition: RomDefinition) -> bool:
        return definition.checksum_layout is not None

    def verify(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> ChecksumReport:
        if definition.checksum_layout is None:
            raise ChecksumError(f"{definition.rom_id.xmlid} has no Hitachi checksum layout")
        return verify_checksums(image, definition.checksum_layout)

    def recalculate(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> bytes:
        if definition.checksum_layout is None:
            raise ChecksumError(f"{definition.rom_id.xmlid} has no Hitachi checksum layout")
        return recalculate_checksums(image, definition.checksum_layout)


def _order_and_validate_domains(
    layout_label: str,
    domains: list[tuple[str, tuple[tuple[int, int], ...], int, int, frozenset[int], int]],
) -> list[int]:
    """Validate non-overlapping storage fields and topologically order checksum domains.

    Each domain tuple is ``(key, fields, start, end_excl, excluded, word_width)`` where
    ``fields`` is a tuple of ``(addr, width)`` byte ranges written by that domain.
    If domain ``i`` writes any byte inside domain ``j``'s non-excluded coverage
    (``i != j``), domain ``i`` must be computed before domain ``j``.
    """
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

    n = len(domains)
    if n <= 1:
        return list(range(n))

    def _field_hits_coverage(
        f_addr: int,
        f_width: int,
        start: int,
        end_excl: int,
        excluded: frozenset[int],
        word_width: int,
    ) -> bool:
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

    deps: list[set[int]] = [set() for _ in range(n)]  # j depends on i -> i before j
    rev: list[set[int]] = [set() for _ in range(n)]
    for i in range(n):
        _ki, fields_i, _si, _ei, _exi, _wi = domains[i]
        for j in range(n):
            if i == j:
                continue
            _kj, _fj, start_j, end_j, excl_j, ww_j = domains[j]
            if any(
                _field_hits_coverage(fa, fw, start_j, end_j, excl_j, ww_j)
                for fa, fw in fields_i
            ):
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
        raise ChecksumError(
            f"{layout_label}: cyclic checksum domain dependency involving {stuck}"
        )
    return order


class NissanXmlChecksumProvider:
    """RomRaider XML Nissan ``std``, ``alt``, and ``alt2`` 32-bit sum/XOR checksum provider."""

    provider_id: str = "nissan-std"
    display_name: str = "Nissan SH705x XML (std / alt / alt2)"
    aliases: tuple[str, ...] = (
        "nissan-std",
        "nissan-alt",
        "nissan-alt2",
        "std",
        "alt",
        "alt2",
    )
    _TYPES: frozenset[str] = frozenset(aliases)

    def _matching_entries(
        self, definition: RomDefinition
    ) -> list[tuple[str, XmlChecksumDef]]:
        mod = (definition.rom_id.checksum_module or "").strip().lower()
        out: list[tuple[str, XmlChecksumDef]] = []
        for cs in definition.xml_checksums:
            raw_type = (cs.type or "").strip().lower()
            eff_type = raw_type if raw_type else (mod if mod in self._TYPES else "")
            if (
                eff_type in self._TYPES
                and cs.start is not None
                and cs.end is not None
                and cs.sum_loc is not None
                and cs.xor_loc is not None
            ):
                out.append((eff_type, cs))
        return out

    def can_handle(self, definition: RomDefinition) -> bool:
        if definition.checksum_layout is not None:
            return False
        return bool(self._matching_entries(definition))

    def _ordered_domains(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> list[tuple[str, str, int, int, int, int | None, frozenset[int]]]:
        """Return validated, topologically ordered domains.

        Each tuple is ``(key, kind, start, end_excl, primary_loc, xor_loc_or_none, excluded)``.
        ``kind`` is ``"runtime32"`` (32-bit SUM + XOR) or ``"sum16"`` (16-bit SUM).
        """
        entries = self._matching_entries(definition)
        if not entries:
            raise ChecksumError(
                f"{definition.rom_id.xmlid}: no valid Nissan XML <checksum> entries"
            )
        img_len = len(image)
        raw_domains: list[tuple[str, str, int, int, int, int | None, frozenset[int]]] = []
        add_sh_sum16 = False
        sum16_b_addr = 0x10000 if img_len == 0x80000 else 0x20000

        for idx, (ctype, cs) in enumerate(entries):
            assert cs.start is not None and cs.end is not None
            assert cs.sum_loc is not None and cs.xor_loc is not None
            start = cs.start
            end_excl = _normalize_xml_end(start, cs.end, 4, img_len)
            sum_loc = cs.sum_loc
            xor_loc = cs.xor_loc
            if (
                not (0 <= sum_loc <= img_len - 4)
                or sum_loc % 4 != 0
                or not (0 <= xor_loc <= img_len - 4)
                or xor_loc % 4 != 0
                or sum_loc == xor_loc
            ):
                raise ChecksumError(
                    f"{definition.rom_id.xmlid}: invalid Nissan checksum fields "
                    f"sumloc={sum_loc:#x} xorloc={xor_loc:#x}"
                )
            excl: set[int] = {sum_loc, xor_loc}
            if cs.skip_loc is not None:
                if not (0 <= cs.skip_loc <= img_len - 4) or cs.skip_loc % 4 != 0:
                    raise ChecksumError(
                        f"{definition.rom_id.xmlid}: invalid skiploc={cs.skip_loc:#x}"
                    )
                excl.add(cs.skip_loc)
            if ctype in ("alt2", "nissan-alt2") and start in (0x8200, 0x8204):
                if start <= 0x8200 < end_excl:
                    excl.add(0x8200)
                if start <= sum16_b_addr < end_excl:
                    excl.add(sum16_b_addr)
                if img_len in (0x80000, 0x100000, 0x180000, 0x200000) and end_excl == img_len:
                    add_sh_sum16 = True
            key = f"{ctype}_{idx}" if len(entries) > 1 else ctype
            raw_domains.append((key, "runtime32", start, end_excl, sum_loc, xor_loc, frozenset(excl)))

        if add_sh_sum16 and sum16_b_addr + 2 <= img_len:
            raw_domains.append(
                ("sum16_a", "sum16", 0x8202, sum16_b_addr, 0x8200, None, frozenset())
            )
            raw_domains.append(
                ("sum16_b", "sum16", sum16_b_addr + 2, img_len, sum16_b_addr, None, frozenset())
            )

        topo_specs: list[tuple[str, tuple[tuple[int, int], ...], int, int, frozenset[int], int]] = []
        for key, kind, start, end_excl, loc1, loc2, excl in raw_domains:
            if kind == "runtime32":
                assert loc2 is not None
                topo_specs.append((key, ((loc1, 4), (loc2, 4)), start, end_excl, excl, 4))
            else:
                topo_specs.append((key, ((loc1, 2),), start, end_excl, excl, 2))
        order = _order_and_validate_domains(
            f"{definition.rom_id.xmlid}:{self.provider_id}", topo_specs
        )
        return [raw_domains[i] for i in order]

    def verify(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> ChecksumReport:
        domains = self._ordered_domains(image, definition)
        statuses: list[ChecksumDomainStatus] = []
        for key, kind, start, end_excl, loc1, loc2, excl in domains:
            if kind == "sum16":
                stored = _read_u(image, loc1, 2)
                calc = _calc_sum16(image, start, end_excl, excl)
                statuses.append(
                    ChecksumDomainStatus(
                        key=key,
                        kind="sum16",
                        field=loc1,
                        stored=stored,
                        calculated=calc,
                    )
                )
            else:
                assert loc2 is not None
                stored_sum = _read_u(image, loc1, 4)
                stored_xor = _read_u(image, loc2, 4)
                calc_xor, calc_sum = _calc_runtime32(image, start, end_excl, excl)
                statuses.append(
                    ChecksumDomainStatus(
                        key=f"{key}_sum",
                        kind="runtime32_sum",
                        field=loc1,
                        stored=stored_sum,
                        calculated=calc_sum,
                    )
                )
                statuses.append(
                    ChecksumDomainStatus(
                        key=f"{key}_xor",
                        kind="runtime32_xor",
                        field=loc2,
                        stored=stored_xor,
                        calculated=calc_xor,
                    )
                )
        return ChecksumReport(
            layout_key=f"{definition.rom_id.xmlid}:{self.provider_id}",
            domains=tuple(statuses),
            provider_id=self.provider_id,
        )

    def recalculate(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> bytes:
        data = bytearray(image)
        domains = self._ordered_domains(data, definition)
        for _key, kind, start, end_excl, loc1, loc2, excl in domains:
            if kind == "sum16":
                calc = _calc_sum16(data, start, end_excl, excl)
                _write_u(data, loc1, 2, calc)
            else:
                assert loc2 is not None
                calc_xor, calc_sum = _calc_runtime32(data, start, end_excl, excl)
                _write_u(data, loc1, 4, calc_sum)
                _write_u(data, loc2, 4, calc_xor)
        result = bytes(data)
        report = self.verify(result, definition)
        if not report.valid:
            bad = ", ".join(
                f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in report.mismatches
            )
            raise ChecksumError(f"recalculated {report.layout_key} failed verification: {bad}")
        return result


class Subaru32BitDensoChecksumProvider:
    """Subaru 32-bit Denso checksum provider (``(sum32 + stored) & 0xFFFFFFFF == 0x5AA5A55A``)."""

    provider_id: str = "subaru-32bit-denso"
    display_name: str = "Subaru 32-bit Denso (0x5AA5A55A)"
    aliases: tuple[str, ...] = (
        "subaru-32bit-denso",
        "subaru-32bit",
        "subaru_32bit",
        "subarudbw",
        "denso-32bit",
        "subaru32",
    )
    _TYPES: frozenset[str] = frozenset(aliases)

    @staticmethod
    def _parse_count(count_raw: str | None, xmlid: str, *, default: int = 32) -> int:
        if count_raw is None:
            return default
        text = count_raw.strip()
        if not text:
            raise ChecksumError(
                f"{xmlid}: invalid Subaru 32-bit descriptor count={count_raw!r}"
            )
        try:
            val = int(text, 0)
        except ValueError as exc:
            raise ChecksumError(
                f"{xmlid}: invalid Subaru 32-bit descriptor count={count_raw!r}"
            ) from exc
        if val <= 0:
            raise ChecksumError(
                f"{xmlid}: Subaru 32-bit descriptor count must be positive, got {val}"
            )
        return val

    def can_handle(self, definition: RomDefinition) -> bool:
        if definition.checksum_layout is not None:
            return False
        mod = (definition.rom_id.checksum_module or "").strip().lower()
        has_sub_tag = False
        has_explicit_invalid = False
        for cs in definition.xml_checksums:
            ctype = (cs.type or "").strip().lower()
            if ctype in self._TYPES or (not ctype and mod in self._TYPES):
                has_sub_tag = True
                extra = _xml_extra_map(cs)
                has_tbl_key = "tableaddr" in extra or "table_addr" in extra
                if has_tbl_key:
                    raw_tbl = extra["tableaddr"] if "tableaddr" in extra else extra["table_addr"]
                    if _parse_opt_hex_int(raw_tbl) is None:
                        has_explicit_invalid = True
                        continue
                    try:
                        self._parse_count(extra.get("count"), definition.rom_id.xmlid)
                    except ChecksumError:
                        has_explicit_invalid = True
                        continue
                    return True
                if "count" in extra:
                    try:
                        self._parse_count(extra["count"], definition.rom_id.xmlid)
                    except ChecksumError:
                        has_explicit_invalid = True
                        continue
                if cs.start is not None and cs.end is not None and cs.sum_loc is not None:
                    return True
        if has_explicit_invalid:
            return False
        if mod in self._TYPES or has_sub_tag:
            fsize = int(definition.rom_id.file_size or 0)
            return fsize in (0x80000, 0x100000)
        return False

    def _resolve_regions(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> list[tuple[str, int, int, int]]:
        img_len = len(image)
        regions: list[tuple[str, int, int, int]] = []
        mod = (definition.rom_id.checksum_module or "").strip().lower()
        has_explicit_spec = False
        fallback_count = 24
        for idx, cs in enumerate(definition.xml_checksums):
            ctype = (cs.type or "").strip().lower()
            if not (ctype in self._TYPES or (not ctype and mod in self._TYPES)):
                continue
            extra = _xml_extra_map(cs)
            has_tbl_key = "tableaddr" in extra or "table_addr" in extra
            if has_tbl_key:
                has_explicit_spec = True
                raw_tbl = extra["tableaddr"] if "tableaddr" in extra else extra["table_addr"]
                table_addr = _parse_opt_hex_int(raw_tbl)
                if table_addr is None:
                    raise ChecksumError(
                        f"{definition.rom_id.xmlid}: invalid Subaru 32-bit tableaddr={raw_tbl!r}"
                    )
                max_entries = self._parse_count(extra.get("count"), definition.rom_id.xmlid)
                tbl_regions = self._read_descriptor_table(image, table_addr, max_entries)
                if not tbl_regions:
                    raise ChecksumError(
                        f"{definition.rom_id.xmlid}: Subaru 32-bit descriptor table at {table_addr:#x} has no valid entries"
                    )
                regions.extend(tbl_regions)
                continue
            if "count" in extra:
                fallback_count = self._parse_count(
                    extra["count"], definition.rom_id.xmlid, default=24
                )
            if cs.start is not None and cs.end is not None and cs.sum_loc is not None:
                has_explicit_spec = True
                end_excl = _normalize_xml_end(cs.start, cs.end, 4, img_len)
                if not (0 <= cs.sum_loc <= img_len - 4) or cs.sum_loc % 4 != 0:
                    raise ChecksumError(
                        f"{definition.rom_id.xmlid}: Subaru 32-bit sumloc={cs.sum_loc:#x} invalid"
                    )
                regions.append((f"subaru32_{idx}", cs.start, end_excl, cs.sum_loc))

        if not regions and not has_explicit_spec:
            # Standard Subaru 32-bit Denso descriptor table fallback at ROM tail.
            default_table = 0xFFBA0 if img_len == 0x100000 else (0x7FBA0 if img_len == 0x80000 else None)
            if default_table is not None:
                regions = self._read_descriptor_table(image, default_table, fallback_count)

        if not regions:
            raise ChecksumError(
                f"{definition.rom_id.xmlid}: no Subaru 32-bit Denso checksum regions found"
            )
        topo_specs = [
            (
                key,
                ((sum_loc, 4),),
                start,
                end_excl,
                frozenset({sum_loc}) if start <= sum_loc < end_excl else frozenset(),
                4,
            )
            for key, start, end_excl, sum_loc in regions
        ]
        order = _order_and_validate_domains(
            f"{definition.rom_id.xmlid}:{self.provider_id}", topo_specs
        )
        return [regions[i] for i in order]

    @staticmethod
    def _read_descriptor_table(
        image: bytes | bytearray, table_addr: int, max_entries: int
    ) -> list[tuple[str, int, int, int]]:
        if max_entries <= 0:
            raise ChecksumError(f"Subaru 32-bit descriptor count must be positive, got {max_entries}")
        img_len = len(image)
        if table_addr < 0 or table_addr % 4 != 0 or table_addr + 12 > img_len:
            raise ChecksumError(
                f"Subaru 32-bit checksum table address {table_addr:#x} out of bounds"
            )
        out: list[tuple[str, int, int, int]] = []
        for idx in range(max_entries):
            off = table_addr + idx * 12
            if off + 12 > img_len:
                break
            start = _read_u(image, off, 4)
            end = _read_u(image, off + 4, 4)
            sum_loc = off + 8
            if start == 0xFFFFFFFF and end == 0xFFFFFFFF:
                break
            if start == 0 and end == 0:
                break
            end_excl = _normalize_xml_end(start, end, 4, img_len)
            out.append((f"subaru32_tbl_{idx}", start, end_excl, sum_loc))
        return out

    @staticmethod
    def _calc_subaru32(
        image: bytes | bytearray, start: int, end_excl: int, sum_loc: int
    ) -> int:
        excl = frozenset({sum_loc}) if start <= sum_loc < end_excl else frozenset()
        _xor_val, sum_val = _calc_runtime32(image, start, end_excl, excl)
        return (SUBARU_32BIT_MAGIC - sum_val) & 0xFFFFFFFF

    def verify(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> ChecksumReport:
        regions = self._resolve_regions(image, definition)
        statuses = [
            ChecksumDomainStatus(
                key=key,
                kind="subaru32_denso",
                field=sum_loc,
                stored=_read_u(image, sum_loc, 4),
                calculated=self._calc_subaru32(image, start, end_excl, sum_loc),
            )
            for key, start, end_excl, sum_loc in regions
        ]
        return ChecksumReport(
            layout_key=f"{definition.rom_id.xmlid}:{self.provider_id}",
            domains=tuple(statuses),
            provider_id=self.provider_id,
        )

    def recalculate(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> bytes:
        data = bytearray(image)
        regions = self._resolve_regions(data, definition)
        for _key, start, end_excl, sum_loc in regions:
            calc = self._calc_subaru32(data, start, end_excl, sum_loc)
            _write_u(data, sum_loc, 4, calc)
        result = bytes(data)
        report = self.verify(result, definition)
        if not report.valid:
            bad = ", ".join(
                f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in report.mismatches
            )
            raise ChecksumError(f"recalculated {report.layout_key} failed verification: {bad}")
        return result


class Subaru16BitChecksumProvider:
    """Subaru 16-bit ECU checksum provider (``(sum16 + stored) & 0xFFFF == 0x5AA5``)."""

    provider_id: str = "subaru-16bit"
    display_name: str = "Subaru 16-bit (0x5AA5)"
    aliases: tuple[str, ...] = ("subaru-16bit", "subaru_16bit", "subaru16")
    _TYPES: frozenset[str] = frozenset(aliases)

    def can_handle(self, definition: RomDefinition) -> bool:
        if definition.checksum_layout is not None:
            return False
        mod = (definition.rom_id.checksum_module or "").strip().lower()
        for cs in definition.xml_checksums:
            ctype = (cs.type or "").strip().lower()
            if (
                (ctype in self._TYPES or (not ctype and mod in self._TYPES))
                and cs.start is not None
                and cs.end is not None
                and cs.sum_loc is not None
            ):
                return True
        return False

    def _resolve_regions(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> list[tuple[str, int, int, int]]:
        img_len = len(image)
        regions: list[tuple[str, int, int, int]] = []
        mod = (definition.rom_id.checksum_module or "").strip().lower()
        for idx, cs in enumerate(definition.xml_checksums):
            ctype = (cs.type or "").strip().lower()
            if not (ctype in self._TYPES or (not ctype and mod in self._TYPES)):
                continue
            if cs.start is not None and cs.end is not None and cs.sum_loc is not None:
                end_excl = _normalize_xml_end(cs.start, cs.end, 2, img_len)
                if not (0 <= cs.sum_loc <= img_len - 2) or cs.sum_loc % 2 != 0:
                    raise ChecksumError(
                        f"{definition.rom_id.xmlid}: Subaru 16-bit sumloc={cs.sum_loc:#x} invalid"
                    )
                regions.append((f"subaru16_{idx}", cs.start, end_excl, cs.sum_loc))
        if not regions:
            raise ChecksumError(
                f"{definition.rom_id.xmlid}: no Subaru 16-bit checksum regions defined"
            )
        topo_specs = [
            (
                key,
                ((sum_loc, 2),),
                start,
                end_excl,
                frozenset({sum_loc}) if start <= sum_loc < end_excl else frozenset(),
                2,
            )
            for key, start, end_excl, sum_loc in regions
        ]
        order = _order_and_validate_domains(
            f"{definition.rom_id.xmlid}:{self.provider_id}", topo_specs
        )
        return [regions[i] for i in order]

    @staticmethod
    def _calc_subaru16(
        image: bytes | bytearray, start: int, end_excl: int, sum_loc: int
    ) -> int:
        excl = frozenset({sum_loc}) if start <= sum_loc < end_excl else frozenset()
        word_sum = _calc_sum16(image, start, end_excl, excl)
        return (SUBARU_16BIT_MAGIC - word_sum) & 0xFFFF

    def verify(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> ChecksumReport:
        regions = self._resolve_regions(image, definition)
        statuses = [
            ChecksumDomainStatus(
                key=key,
                kind="subaru16",
                field=sum_loc,
                stored=_read_u(image, sum_loc, 2),
                calculated=self._calc_subaru16(image, start, end_excl, sum_loc),
            )
            for key, start, end_excl, sum_loc in regions
        ]
        return ChecksumReport(
            layout_key=f"{definition.rom_id.xmlid}:{self.provider_id}",
            domains=tuple(statuses),
            provider_id=self.provider_id,
        )

    def recalculate(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> bytes:
        data = bytearray(image)
        regions = self._resolve_regions(data, definition)
        for _key, start, end_excl, sum_loc in regions:
            calc = self._calc_subaru16(data, start, end_excl, sum_loc)
            _write_u(data, sum_loc, 2, calc)
        result = bytes(data)
        report = self.verify(result, definition)
        if not report.valid:
            bad = ", ".join(
                f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in report.mismatches
            )
            raise ChecksumError(f"recalculated {report.layout_key} failed verification: {bad}")
        return result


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


_DEFAULT_CHECKSUM_REGISTRY: ChecksumRegistry | None = None


def default_checksum_registry() -> ChecksumRegistry:
    global _DEFAULT_CHECKSUM_REGISTRY
    if _DEFAULT_CHECKSUM_REGISTRY is None:
        _DEFAULT_CHECKSUM_REGISTRY = ChecksumRegistry(
            (
                HitachiSh705xChecksumProvider(),
                NissanXmlChecksumProvider(),
                Subaru32BitDensoChecksumProvider(),
                Subaru16BitChecksumProvider(),
            )
        )
    return _DEFAULT_CHECKSUM_REGISTRY


def resolve_checksum_provider(
    definition: RomDefinition,
    *,
    registry: ChecksumRegistry | None = None,
) -> ChecksumProvider | None:
    """Return the first registered ``ChecksumProvider`` handling ``definition``, or ``None``."""
    reg = registry if registry is not None else default_checksum_registry()
    return reg.resolve(definition)


def verify_rom_definition_checksums(
    image: bytes | bytearray,
    definition: RomDefinition,
    *,
    registry: ChecksumRegistry | None = None,
) -> ChecksumReport | None:
    """Verify checksums using the matching pluggable provider, or return ``None`` if unregistered."""
    provider = resolve_checksum_provider(definition, registry=registry)
    if provider is None:
        return None
    return provider.verify(image, definition)


def recalculate_rom_definition_checksums(
    image: bytes | bytearray,
    definition: RomDefinition,
    *,
    registry: ChecksumRegistry | None = None,
) -> bytes:
    """Recalculate checksums using the matching provider, or return ``bytes(image)`` unmodified."""
    provider = resolve_checksum_provider(definition, registry=registry)
    if provider is None:
        return bytes(image)
    return provider.recalculate(image, definition)
