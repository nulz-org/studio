"""Shared fixtures and simulator provider for ROM supersession tests."""

from __future__ import annotations

import hashlib
from typing import Any

from nulz.flashing import (
    FlashCapabilities,
    FlashEcuIdentity,
    SimulatedFlashProvider,
)
from nulz.plugins.api import FlashResult
from nulz.rom import (
    ChecksumLayoutDef,
    RomDefinition,
    RomIdDef,
    Runtime32DomainDef,
    StockPrefixDef,
    Sum16DomainDef,
)
from nulz.rom.checksums import ChecksumReport, recalculate_checksums, verify_checksums


def _sample_table(table_id: str = "tbl_fuel", addr: int = 0x200) -> dict[str, Any]:
    return {
        "id": table_id,
        "type": "2D",
        "name": "Target Fuel",
        "category": "Fuel",
        "description": "Synthetic 2D table",
        "address": addr,
        "storage_type": "uint8",
        "endian": "big",
        "size_x": 4,
        "size_y": 1,
        "scaling": {
            "units": "raw",
            "expression": "x",
            "to_raw": "x",
            "format": "0",
        },
    }


def _rom_entry(
    xmlid: str,
    *,
    internal_id_address: int = 0x100,
    file_size: int = 0x400,
    tables: list[dict[str, Any]] | None = None,
    inherits_tables_from: str | None = None,
    checksum_layout: dict[str, Any] | None = None,
    live_tuning: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "rom_id": {
            "xmlid": xmlid,
            "internal_id_address": internal_id_address,
            "internal_id_string": xmlid,
            "ecu_id": xmlid,
            "make": "Generic",
            "model": "Bench",
            "file_size": file_size,
        }
    }
    if tables is not None:
        entry["tables"] = tables
    if inherits_tables_from is not None:
        entry["inherits_tables_from"] = inherits_tables_from
    if checksum_layout is not None:
        entry["checksum_layout"] = checksum_layout
    if live_tuning is not None:
        entry["live_tuning"] = live_tuning
    return entry


def _sample_supersession_dict(
    source: str = "ECU_V2",
    target: str = "ECU_V3",
    *,
    bl_sha256: str = "a" * 64,
    flash_size: int = 0x4000,
    splice_offset: int = 0x1000,
    bl_start: int = 0x0000,
    bl_end: int = 0x1000,
    required_key32: list[int] | None = None,
    requires_full_write: bool = True,
) -> dict[str, Any]:
    return {
        "source": source,
        "target": target,
        "kind": "factory-update",
        "mcu": "MCU-SIM",
        "flash_size": flash_size,
        "splice_offset": splice_offset,
        "bootloader_hash_start": bl_start,
        "bootloader_hash_end": bl_end,
        "required_key32": required_key32 if required_key32 is not None else [0x11223344],
        "allowed_bootloader_sha256": [bl_sha256],
        "requires_full_write": requires_full_write,
        "trim_scope": "Sedan 5AT",
        "tcm_pairing_note": "Verify TCM software revision matches target calibration.",
        "evidence": "bench-verified",
        "notes": "Direct calibration upgrade on identical hardware.",
    }


class _LayoutChecksumProvider:
    provider_id = "test-layout-cs"
    display_name = "Test Layout Checksums"
    aliases: tuple[str, ...] = ("test-layout-cs",)

    def can_handle(self, definition: RomDefinition) -> bool:
        return definition.checksum_layout is not None

    def verify(self, image: bytes | bytearray, definition: RomDefinition) -> ChecksumReport:
        assert definition.checksum_layout is not None
        return verify_checksums(image, definition.checksum_layout)

    def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes:
        assert definition.checksum_layout is not None
        return recalculate_checksums(image, definition.checksum_layout)


class _SupersessionSimProvider(SimulatedFlashProvider):
    """Simulator with configurable identity metadata, part prefixes, and write path tracking."""

    def __init__(
        self,
        initial_rom: bytes | bytearray,
        *,
        ecu_id: str,
        rom_id: str,
        key32_field: str = "key32",
        key32_value: str | None = "0x11223344",
        part_prefixes: tuple[str, ...] = (),
        block_size: int = 0x1000,
        protected_prefix_bytes: int = 0x1000,
    ) -> None:
        super().__init__(
            initial_rom,
            ecu_id=ecu_id,
            rom_id=rom_id,
            mcu="MCU-SIM",
            block_size=block_size,
            chunk_size=0x1000,
            write_hardware_qualified=True,
        )
        self._key32_field = key32_field
        self._key32_value = key32_value
        self._part_prefixes = part_prefixes
        self._protected_prefix_bytes = protected_prefix_bytes
        self.write_rom_calls = 0
        self.write_blocks_direct_calls = 0
        self.last_written_image: bytes | None = None

    def capabilities(self) -> FlashCapabilities:
        base = super().capabilities()
        return FlashCapabilities(
            supports_read=base.supports_read,
            supports_verify=base.supports_verify,
            supports_write=base.supports_write,
            supports_block_write=base.supports_block_write,
            supports_recovery=base.supports_recovery,
            write_hardware_qualified=base.write_hardware_qualified,
            read_only_default=base.read_only_default,
            supported_transports=base.supported_transports,
            expected_rom_sizes=base.expected_rom_sizes,
            block_size=base.block_size,
            protected_prefix_bytes=self._protected_prefix_bytes,
            ecu_part_prefixes=self._part_prefixes,
        )

    def identify_ecu(self, connection=None) -> FlashEcuIdentity:
        extra: dict[str, str] = {}
        if self._key32_value is not None:
            extra[self._key32_field] = self._key32_value
        return FlashEcuIdentity(
            ecu_id=self.ecu_id,
            rom_id=self.rom_id,
            mcu=self.mcu,
            rom_size=len(self._memory),
            protocol="simulated",
            battery_voltage=self.battery_voltage,
            in_bootloader=self.corrupted,
            extra=extra,
        )

    def _write_protected_blocks(
        self, connection, image, blocks, *, confirmed=False, on_progress=None
    ) -> FlashResult:
        prot = max(0, min(self._protected_prefix_bytes, len(self._memory)))
        saved_prefix = bytes(self._memory[:prot]) if prot > 0 else b""
        eff_blocks = (
            [b for b in blocks if (b + 1) * self.block_size > prot] if prot > 0 else list(blocks)
        )
        res = super().write_blocks(
            connection, image, eff_blocks, confirmed=confirmed, on_progress=on_progress
        )
        if prot > 0:
            self._memory[:prot] = saved_prefix
        return res

    def write_blocks(
        self, connection, image, blocks, *, confirmed=False, on_progress=None
    ) -> FlashResult:
        self.write_blocks_direct_calls += 1
        prot = max(0, min(self._protected_prefix_bytes, len(self._memory)))
        block_list = list(blocks)
        if prot > 0:
            protected = [b for b in block_list if (b + 1) * self.block_size <= prot]
            if protected:
                return FlashResult(
                    ok=False,
                    detail=f"block write rejected: blocks {protected} overlap protected prefix.",
                    ecu_modified=False,
                )
        return self._write_protected_blocks(
            connection, image, block_list, confirmed=confirmed, on_progress=on_progress
        )

    def write_rom(
        self,
        connection,
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress=None,
    ) -> FlashResult:
        self.write_rom_calls += 1
        self.last_written_image = bytes(image)
        total_blocks = max(1, (len(image) + self.block_size - 1) // self.block_size)
        return self._write_protected_blocks(
            connection,
            image,
            range(total_blocks),
            confirmed=confirmed,
            on_progress=on_progress,
        )

    def recover_ecu(
        self,
        connection,
        backup_image: bytes,
        *,
        confirmed: bool = False,
        on_progress=None,
    ) -> FlashResult:
        prot = max(0, min(self._protected_prefix_bytes, len(self._memory)))
        saved_prefix = bytes(self._memory[:prot]) if prot > 0 else b""
        res = super().recover_ecu(
            connection, backup_image, confirmed=confirmed, on_progress=on_progress
        )
        if prot > 0:
            self._memory[:prot] = saved_prefix
        return res

    def verify_rom(
        self,
        connection,
        image: bytes,
        *,
        on_progress=None,
    ) -> FlashResult:
        prot = max(0, min(self._protected_prefix_bytes, len(self._memory)))
        if prot <= 0:
            return super().verify_rom(connection, image, on_progress=on_progress)
        self.last_ecu_identity = self.identify_ecu(connection)
        if self.fail_verify:
            return FlashResult(ok=False, detail="simulated verification failure")
        total = len(self._memory)
        if on_progress is not None:
            for off in range(prot, total, self.chunk_size):
                on_progress(min(total, off + self.chunk_size), total)
        ecu_region = bytes(self._memory[prot:])
        img_region = bytes(image[prot:])
        ecu_sha = hashlib.sha256(ecu_region).hexdigest()
        img_sha = hashlib.sha256(img_region).hexdigest()
        if ecu_region == img_region:
            return FlashResult(
                ok=True,
                bytes_transferred=len(img_region),
                sha256=ecu_sha,
                detail=f"Verified writable region SHA-256 {ecu_sha[:12]}.",
            )
        return FlashResult(
            ok=False,
            bytes_transferred=len(ecu_region),
            sha256=ecu_sha,
            detail=f"SHA-256 mismatch: ecu={ecu_sha[:12]} image={img_sha[:12]}",
        )


def _build_checksummed_rom(
    *,
    rom_id: str,
    prefix_fill: int,
    body_fill: int,
    size: int = 0x4000,
    splice_offset: int = 0x1000,
    id_offset: int = 0x1100,
    writable_covers_prefix: bool = False,
) -> tuple[bytes, ChecksumLayoutDef, RomDefinition]:
    """Build a synthetic ROM image with low-ROM boot sum16 + writable sum16 & runtime32 domains."""
    buf = bytearray(size)
    for idx in range(splice_offset):
        buf[idx] = (prefix_fill + idx * 3) & 0xFF
    for idx in range(splice_offset, size):
        buf[idx] = (body_fill + idx * 5) & 0xFF
    encoded = rom_id.encode("latin-1")
    buf[id_offset : id_offset + len(encoded)] = encoded

    boot_sum16 = Sum16DomainDef(
        key="sum16_boot",
        field=0x0FFE,
        start=0x0000,
        end=0x1000,
        exclusions=frozenset({0x0FFE}),
    )
    main_start = 0x0000 if writable_covers_prefix else splice_offset
    cal_sum16 = Sum16DomainDef(
        key="sum16_cal",
        field=0x3FF0,
        start=main_start,
        end=0x3FF2,
        exclusions=frozenset({0x3FF0}),
    )
    rt32 = Runtime32DomainDef(
        key="runtime32_main",
        sum_field=0x3FF8,
        xor_field=0x3FFC,
        start=main_start,
        end=0x4000,
        exclusions=frozenset({0x3FF8, 0x3FFC}),
    )
    # Compute boot sum16 inside prefix first so prefix hash is stable.
    raw_layout = ChecksumLayoutDef(
        key=f"{rom_id}_layout",
        rom_size=size,
        recalculation_order=("sum16_boot", "sum16_cal", "runtime32_main"),
        sum16_domains=(boot_sum16, cal_sum16),
        runtime32_domains=(rt32,),
        build_stock_prefix=None,
    )
    img = recalculate_checksums(bytes(buf), raw_layout)
    prefix_sha = hashlib.sha256(img[:splice_offset]).hexdigest()
    layout_with_prefix = ChecksumLayoutDef(
        key=f"{rom_id}_layout",
        rom_size=size,
        recalculation_order=("sum16_boot", "sum16_cal", "runtime32_main"),
        sum16_domains=(boot_sum16, cal_sum16),
        runtime32_domains=(rt32,),
        build_stock_prefix=StockPrefixDef(
            end=splice_offset,
            sha256=prefix_sha,
            retained_sum16="sum16_boot",
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid=rom_id,
            ecu_id=rom_id,
            internal_id_address=id_offset,
            internal_id_string=rom_id,
            file_size=size,
        ),
        checksum_layout=layout_with_prefix,
        tables=(),
    )
    return img, layout_with_prefix, rom_def
