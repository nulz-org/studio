"""Headless Qt UI tests for declared ROM supersession in FlashDialog (#286)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from nulz.flashing import FlashCapabilities, FlashEcuIdentity, SimulatedFlashProvider
from nulz.plugins.api import FlashRegistry
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.rom import (
    ChecksumLayoutDef,
    RomDefinition,
    RomIdDef,
    RomSupersession,
    Runtime32DomainDef,
    StockPrefixDef,
    Sum16DomainDef,
)
from nulz.rom.checksums import ChecksumRegistry, recalculate_checksums, verify_checksums


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


class _LayoutCsProvider:
    provider_id = "qt-layout-cs"
    display_name = "Qt Layout Checksums"
    aliases = ("qt-layout-cs",)

    def can_handle(self, definition: RomDefinition) -> bool:
        return definition.checksum_layout is not None

    def verify(self, image: bytes | bytearray, definition: RomDefinition):
        assert definition.checksum_layout is not None
        return verify_checksums(image, definition.checksum_layout)

    def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes:
        assert definition.checksum_layout is not None
        return recalculate_checksums(image, definition.checksum_layout)


class _SimSupProvider(SimulatedFlashProvider):
    def __init__(self, initial_rom: bytes, *, ecu_id: str, rom_id: str) -> None:
        super().__init__(
            initial_rom,
            provider_id="sim.supersession",
            display_name="Simulated Supersession Flasher",
            ecu_id=ecu_id,
            rom_id=rom_id,
            mcu="MCU-SH-SIM",
            block_size=0x1000,
            chunk_size=0x1000,
            write_hardware_qualified=True,
        )

    def capabilities(self) -> FlashCapabilities:
        base = super().capabilities()
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=True,
            read_only_default=True,
            supported_transports=base.supported_transports,
            expected_rom_sizes=base.expected_rom_sizes,
            block_size=base.block_size,
            protected_prefix_bytes=0x1000,
        )

    def identify_ecu(self, connection=None) -> FlashEcuIdentity:
        return FlashEcuIdentity(
            ecu_id=self.ecu_id,
            rom_id=self.rom_id,
            mcu=self.mcu,
            rom_size=len(self._memory),
            protocol="simulated",
            battery_voltage=12.6,
            extra={"key32": "0x11223344"},
        )


def _make_rom(rom_id: str, *, prefix_fill: int, body_fill: int) -> tuple[bytes, RomDefinition]:
    size = 0x4000
    splice = 0x1000
    id_off = 0x1100
    buf = bytearray(size)
    for i in range(splice):
        buf[i] = (prefix_fill + i * 3) & 0xFF
    for i in range(splice, size):
        buf[i] = (body_fill + i * 5) & 0xFF
    buf[id_off : id_off + len(rom_id)] = rom_id.encode("latin-1")

    boot = Sum16DomainDef("sum16_boot", 0x0FFE, 0x0000, 0x1000, frozenset({0x0FFE}))
    cal = Sum16DomainDef("sum16_cal", 0x3FF0, splice, 0x3FF2, frozenset({0x3FF0}))
    rt = Runtime32DomainDef("rt32", 0x3FFC, 0x3FF8, splice, size, frozenset({0x3FF8, 0x3FFC}))
    raw_layout = ChecksumLayoutDef(
        key=f"{rom_id}_cs",
        rom_size=size,
        recalculation_order=("sum16_boot", "sum16_cal", "rt32"),
        sum16_domains=(boot, cal),
        runtime32_domains=(rt,),
    )
    img = recalculate_checksums(bytes(buf), raw_layout)
    layout = ChecksumLayoutDef(
        key=f"{rom_id}_cs",
        rom_size=size,
        recalculation_order=("sum16_boot", "sum16_cal", "rt32"),
        sum16_domains=(boot, cal),
        runtime32_domains=(rt,),
        build_stock_prefix=StockPrefixDef(
            end=splice,
            sha256=hashlib.sha256(img[:splice]).hexdigest(),
            retained_sum16="sum16_boot",
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid=rom_id,
            ecu_id=rom_id,
            internal_id_address=id_off,
            internal_id_string=rom_id,
            file_size=size,
        ),
        checksum_layout=layout,
        tables=(),
    )
    return img, rom_def


def test_flash_dialog_supersession_toggle_confirm_and_write(tmp_path: Path) -> None:
    _ensure_qapp()
    v2_img, _v2_def = _make_rom("ECU_V2", prefix_fill=0x11, body_fill=0x22)
    v3_img, v3_def = _make_rom("ECU_V3", prefix_fill=0x99, body_fill=0x55)
    bl_sha = hashlib.sha256(v2_img[:0x1000]).hexdigest().lower()
    sup = RomSupersession(
        source="ECU_V2",
        target="ECU_V3",
        kind="factory-update",
        mcu="MCU-SH-SIM",
        flash_size=len(v3_img),
        splice_offset=0x1000,
        bootloader_hash_start=0x0000,
        bootloader_hash_end=0x1000,
        required_key32=(0x11223344,),
        allowed_bootloader_sha256=(bl_sha,),
        requires_full_write=True,
        trim_scope="Sedan 5AT",
        tcm_pairing_note="Verify TCM pairing.",
    )
    sim = _SimSupProvider(v2_img, ecu_id="ECU_V2", rom_id="ECU_V2")
    reg = FlashRegistry((sim,))
    cs_reg = ChecksumRegistry((_LayoutCsProvider(),))

    dlg = FlashDialog(
        reg,
        checksum_registry=cs_reg,
        connection_factory=lambda _prov: object(),
        active_rom_bytes=v3_img,
        active_rom_definition=v3_def,
        active_rom_label="ECU_V3.bin",
        supersessions={sup.source: sup},
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        # Unchecked by default (fail-closed)
        assert not dlg.allow_supersession_checkbox.isChecked()
        assert not dlg.current_policy().allow_declared_supersession

        # Probe ECU identity -> supersession detail shown
        assert dlg.start_identify() is True
        ident = dlg.wait_for_operation()
        assert ident is not None
        assert ident.rom_id == "ECU_V2"
        assert "ECU_V2 -> ECU_V3" in dlg.supersession_detail_label.text()
        assert "Sedan 5AT" in dlg.supersession_detail_label.text()

        # Enable supersession checkbox -> policy enforces full write + backup + ROM ID match
        dlg.allow_supersession_checkbox.setChecked(True)
        pol = dlg.current_policy()
        assert pol.allow_declared_supersession is True
        assert pol.require_rom_id_match is True
        assert pol.require_readback_backup is True
        assert pol.backup_dir == tmp_path

        confirm = dlg.build_confirm_dialog("write")
        assert confirm.confirm_btn.isEnabled()
        assert confirm.selected_write_choice() == "full"
        assert confirm.mode_combo is not None
        assert confirm.mode_combo.count() == 1
        assert confirm.supersession_label is not None
        assert "ECU_V2 -> ECU_V3" in confirm.supersession_label.text()
        confirm.deleteLater()

        # End-to-end simulated V2 -> V3 full write with in-memory prefix splice
        outcome = dlg.run_write(mode="full")
        assert outcome.ok, outcome.error
        assert sim.rom_bytes == v2_img[:0x1000] + v3_img[0x1000:]
        assert outcome.backup_path is not None and outcome.backup_path.is_file()
        assert "Supersession [OK]" in dlg.log_box.toPlainText()
    finally:
        dlg.cleanup_signals()
        dlg.deleteLater()
