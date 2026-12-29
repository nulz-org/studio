"""Subaru 32-bit Denso and 16-bit ECU checksum providers."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

from nulz.rom.checksum_core import (
    ChecksumDomainStatus,
    ChecksumError,
    ChecksumReport,
    DomainSpec,
    _calc_runtime32,
    _calc_sum16,
    _normalize_xml_end,
    _order_and_validate_domains,
    _parse_opt_hex_int,
    _read_u,
    _write_u,
    _xml_extra_map,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.rom.models import RomDefinition, XmlChecksumDef

SUBARU_32BIT_MAGIC = 0x5AA5A55A
SUBARU_16BIT_MAGIC = 0x5AA5
SUBARU_32BIT_FILE_SIZES: frozenset[int] = frozenset({0x80000, 0x100000})
SUBARU_32BIT_ENTRY_BYTES: int = 12
SUBARU_32BIT_DEFAULT_TABLE_COUNT: int = 32
SUBARU_32BIT_FALLBACK_COUNT: int = 24
SUBARU_32BIT_FALLBACK_TABLES: Mapping[int, int] = MappingProxyType(
    {
        0x80000: 0x7FBA0,
        0x100000: 0xFFBA0,
    }
)
SUBARU_32BIT_ALIASES: tuple[str, ...] = (
    "subaru-32bit-denso",
    "subaru-32bit",
    "subaru_32bit",
    "subarudbw",
    "denso-32bit",
    "subaru32",
)
SUBARU_32BIT_TYPES: frozenset[str] = frozenset(SUBARU_32BIT_ALIASES)


def _parse_subaru32_count(
    count_raw: str | None, xmlid: str, *, default: int = SUBARU_32BIT_DEFAULT_TABLE_COUNT
) -> int:
    if count_raw is None:
        return default
    text = count_raw.strip()
    if not text:
        raise ChecksumError(f"{xmlid}: invalid Subaru 32-bit descriptor count={count_raw!r}")
    try:
        val = int(text, 0)
    except ValueError as exc:
        raise ChecksumError(
            f"{xmlid}: invalid Subaru 32-bit descriptor count={count_raw!r}"
        ) from exc
    if val <= 0:
        raise ChecksumError(f"{xmlid}: Subaru 32-bit descriptor count must be positive, got {val}")
    return val


def _subaru32_explicit_table_range(extra: Mapping[str, str], xmlid: str, img_len: int) -> range:
    raw_tbl = extra["tableaddr"] if "tableaddr" in extra else extra["table_addr"]
    addr = _parse_opt_hex_int(raw_tbl)
    if addr is None or addr < 0 or addr % 4 != 0 or addr + SUBARU_32BIT_ENTRY_BYTES > img_len:
        return range(0)
    try:
        count = _parse_subaru32_count(
            extra.get("count"), xmlid, default=SUBARU_32BIT_DEFAULT_TABLE_COUNT
        )
    except ChecksumError:
        return range(0)
    return range(addr, min(addr + count * SUBARU_32BIT_ENTRY_BYTES, img_len))


def _parse_subaru32_fallback_count(count_raw: str, xmlid: str) -> int | None:
    try:
        return _parse_subaru32_count(count_raw, xmlid, default=SUBARU_32BIT_FALLBACK_COUNT)
    except ChecksumError:
        return None


def subaru32_descriptor_offsets(
    definition: RomDefinition,
    img_len: int,
    *,
    include_fallback: bool = False,
) -> frozenset[int]:
    """Return static ROM byte offsets occupied by Subaru 32-bit descriptor tables."""
    if img_len <= 0:
        return frozenset()
    mod = (definition.rom_id.checksum_module or "").strip().lower()
    xmlid = definition.rom_id.xmlid
    offsets: set[int] = set()
    has_sub_tag = False
    has_explicit_spec = False
    has_explicit_invalid = False
    fallback_count = SUBARU_32BIT_FALLBACK_COUNT
    for cs in definition.xml_checksums:
        ctype = (cs.type or "").strip().lower()
        if not (ctype in SUBARU_32BIT_TYPES or (not ctype and mod in SUBARU_32BIT_TYPES)):
            continue
        has_sub_tag = True
        extra = _xml_extra_map(cs)
        if "tableaddr" in extra or "table_addr" in extra:
            has_explicit_spec = True
            offsets.update(_subaru32_explicit_table_range(extra, xmlid, img_len))
            continue
        if "count" in extra:
            parsed_cnt = _parse_subaru32_fallback_count(extra["count"], xmlid)
            if parsed_cnt is None:
                has_explicit_invalid = True
            else:
                fallback_count = parsed_cnt
        if cs.start is not None and cs.end is not None and cs.sum_loc is not None:
            has_explicit_spec = True
    if (
        include_fallback
        and not has_explicit_spec
        and not has_explicit_invalid
        and (mod in SUBARU_32BIT_TYPES or has_sub_tag)
    ):
        default_table = SUBARU_32BIT_FALLBACK_TABLES.get(img_len)
        if default_table is not None:
            offsets.update(
                range(
                    default_table,
                    min(default_table + fallback_count * SUBARU_32BIT_ENTRY_BYTES, img_len),
                )
            )
    return frozenset(offsets)


class Subaru32BitDensoChecksumProvider:
    """Subaru 32-bit Denso checksum provider (``(sum32 + stored) & 0xFFFFFFFF == 0x5AA5A55A``)."""

    provider_id: str = "subaru-32bit-denso"
    display_name: str = "Subaru 32-bit Denso (0x5AA5A55A)"
    aliases: tuple[str, ...] = SUBARU_32BIT_ALIASES
    _TYPES: frozenset[str] = SUBARU_32BIT_TYPES

    @staticmethod
    def _parse_count(
        count_raw: str | None, xmlid: str, *, default: int = SUBARU_32BIT_DEFAULT_TABLE_COUNT
    ) -> int:
        return _parse_subaru32_count(count_raw, xmlid, default=default)

    def _check_xml_entry(self, cs: XmlChecksumDef, xmlid: str) -> str:
        """Return ``'valid'``, ``'invalid'``, or ``'neutral'`` for one matching XML tag."""
        extra = _xml_extra_map(cs)
        if "tableaddr" in extra or "table_addr" in extra:
            raw_tbl = extra.get("tableaddr", extra.get("table_addr"))
            if _parse_opt_hex_int(raw_tbl) is None:
                return "invalid"
            try:
                self._parse_count(extra.get("count"), xmlid)
            except ChecksumError:
                return "invalid"
            return "valid"
        if "count" in extra:
            try:
                self._parse_count(extra["count"], xmlid)
            except ChecksumError:
                return "invalid"
        if cs.start is not None and cs.end is not None and cs.sum_loc is not None:
            return "valid"
        return "neutral"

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
                verdict = self._check_xml_entry(cs, definition.rom_id.xmlid)
                if verdict == "valid":
                    return True
                if verdict == "invalid":
                    has_explicit_invalid = True
        if has_explicit_invalid:
            return False
        if mod in self._TYPES or has_sub_tag:
            fsize = int(definition.rom_id.file_size or 0)
            return fsize in SUBARU_32BIT_FILE_SIZES
        return False

    def checksum_offsets(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> frozenset[int]:
        """Return static ROM byte offsets occupied by Subaru 32-bit descriptor tables."""
        if definition.checksum_layout is not None:
            return frozenset()
        return subaru32_descriptor_offsets(definition, len(image), include_fallback=True)

    def _resolve_xml_entry(
        self,
        idx: int,
        cs: XmlChecksumDef,
        image: bytes | bytearray,
        xmlid: str,
        fallback_count: int,
    ) -> tuple[list[tuple[str, int, int, int]], bool, int]:
        extra = _xml_extra_map(cs)
        if "tableaddr" in extra or "table_addr" in extra:
            raw_tbl = extra["tableaddr"] if "tableaddr" in extra else extra["table_addr"]
            table_addr = _parse_opt_hex_int(raw_tbl)
            if table_addr is None:
                raise ChecksumError(f"{xmlid}: invalid Subaru 32-bit tableaddr={raw_tbl!r}")
            max_entries = self._parse_count(extra.get("count"), xmlid)
            tbl_regions = self._read_descriptor_table(image, table_addr, max_entries)
            if not tbl_regions:
                raise ChecksumError(
                    f"{xmlid}: Subaru 32-bit descriptor table at {table_addr:#x} "
                    "has no valid entries"
                )
            return tbl_regions, True, fallback_count
        if "count" in extra:
            fallback_count = self._parse_count(
                extra["count"], xmlid, default=SUBARU_32BIT_FALLBACK_COUNT
            )
        if cs.start is not None and cs.end is not None and cs.sum_loc is not None:
            img_len = len(image)
            end_excl = _normalize_xml_end(cs.start, cs.end, 4, img_len)
            if not (0 <= cs.sum_loc <= img_len - 4) or cs.sum_loc % 4 != 0:
                raise ChecksumError(f"{xmlid}: Subaru 32-bit sumloc={cs.sum_loc:#x} invalid")
            return [(f"subaru32_{idx}", cs.start, end_excl, cs.sum_loc)], True, fallback_count
        return [], False, fallback_count

    def _resolve_regions(
        self, image: bytes | bytearray, definition: RomDefinition
    ) -> list[tuple[str, int, int, int]]:
        img_len = len(image)
        regions: list[tuple[str, int, int, int]] = []
        mod = (definition.rom_id.checksum_module or "").strip().lower()
        has_explicit_spec = False
        fallback_count = SUBARU_32BIT_FALLBACK_COUNT
        for idx, cs in enumerate(definition.xml_checksums):
            ctype = (cs.type or "").strip().lower()
            if not (ctype in self._TYPES or (not ctype and mod in self._TYPES)):
                continue
            entry_regions, explicit, fallback_count = self._resolve_xml_entry(
                idx, cs, image, definition.rom_id.xmlid, fallback_count
            )
            has_explicit_spec = has_explicit_spec or explicit
            regions.extend(entry_regions)

        if not regions and not has_explicit_spec:
            default_table = SUBARU_32BIT_FALLBACK_TABLES.get(img_len)
            if default_table is not None:
                regions = self._read_descriptor_table(image, default_table, fallback_count)

        if not regions:
            raise ChecksumError(
                f"{definition.rom_id.xmlid}: no Subaru 32-bit Denso checksum regions found"
            )
        topo_specs: list[DomainSpec] = [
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
            raise ChecksumError(
                f"Subaru 32-bit descriptor count must be positive, got {max_entries}"
            )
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
            if (start == 0xFFFFFFFF and end == 0xFFFFFFFF) or (start == 0 and end == 0):
                break
            end_excl = _normalize_xml_end(start, end, 4, img_len)
            out.append((f"subaru32_tbl_{idx}", start, end_excl, sum_loc))
        return out

    @staticmethod
    def _calc_subaru32(image: bytes | bytearray, start: int, end_excl: int, sum_loc: int) -> int:
        excl = frozenset({sum_loc}) if start <= sum_loc < end_excl else frozenset()
        _xor_val, sum_val = _calc_runtime32(image, start, end_excl, excl)
        return (SUBARU_32BIT_MAGIC - sum_val) & 0xFFFFFFFF

    def verify(self, image: bytes | bytearray, definition: RomDefinition) -> ChecksumReport:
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

    def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes:
        data = bytearray(image)
        regions = self._resolve_regions(data, definition)
        for _key, start, end_excl, sum_loc in regions:
            calc = self._calc_subaru32(data, start, end_excl, sum_loc)
            _write_u(data, sum_loc, 4, calc)
        result = bytes(data)
        report = self.verify(result, definition)
        if not report.valid:
            bad = ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in report.mismatches)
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
        topo_specs: list[DomainSpec] = [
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
    def _calc_subaru16(image: bytes | bytearray, start: int, end_excl: int, sum_loc: int) -> int:
        excl = frozenset({sum_loc}) if start <= sum_loc < end_excl else frozenset()
        word_sum = _calc_sum16(image, start, end_excl, excl)
        return (SUBARU_16BIT_MAGIC - word_sum) & 0xFFFF

    def verify(self, image: bytes | bytearray, definition: RomDefinition) -> ChecksumReport:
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

    def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes:
        data = bytearray(image)
        regions = self._resolve_regions(data, definition)
        for _key, start, end_excl, sum_loc in regions:
            calc = self._calc_subaru16(data, start, end_excl, sum_loc)
            _write_u(data, sum_loc, 2, calc)
        result = bytes(data)
        report = self.verify(result, definition)
        if not report.valid:
            bad = ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in report.mismatches)
            raise ChecksumError(f"recalculated {report.layout_key} failed verification: {bad}")
        return result
