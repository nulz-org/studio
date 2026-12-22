"""Headless Qt UI tests for declared ROM supersession in FlashDialog (#286)."""

from __future__ import annotations

import hashlib
import os
from typing import TYPE_CHECKING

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

if TYPE_CHECKING:
    from pathlib import Path


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    return app


class _LayoutCsProvider:
    provider_id: str = "qt-layout-cs"
    display_name: str = "Qt Layout Checksums"
    aliases: tuple[str, ...] = ("qt-layout-cs",)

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
            mcu="MCU-SIM",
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
        mcu="MCU-SIM",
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
        # 1. Unchecked by default (fail-closed)
        assert not dlg.allow_supersession_checkbox.isChecked()
        pol_default = dlg.current_policy()
        assert pol_default.allow_declared_supersession is False
        assert pol_default.require_rom_id_match is True

        # 2. Blind supersession approval without Identify ECU is blocked in confirm dialog
        # and start_write.
        dlg.allow_supersession_checkbox.setChecked(True)
        blind_confirm = dlg.build_confirm_dialog("write")
        assert not blind_confirm.confirm_btn.isEnabled()
        assert "Identify ECU" in blind_confirm.blockers_label.text()
        blind_confirm.deleteLater()
        assert dlg.start_write(mode="full") is False
        assert sim.write_calls == 0

        # 3. Uncheck checkbox, identify ECU -> mismatch is BLOCKED when unchecked (no bypass!).
        dlg.allow_supersession_checkbox.setChecked(False)
        assert dlg.start_identify() is True
        ident = dlg.wait_for_operation()
        assert isinstance(ident, FlashEcuIdentity)
        assert ident.rom_id == "ECU_V2"
        assert "ECU_V2 -> ECU_V3" in dlg.supersession_detail_label.text()
        assert "Sedan 5AT" in dlg.supersession_detail_label.text()

        unchecked_confirm = dlg.build_confirm_dialog("write")
        assert not unchecked_confirm.confirm_btn.isEnabled()
        assert "Allow declared ROM supersession" in unchecked_confirm.blockers_label.text()
        unchecked_confirm.deleteLater()
        unchecked_out = dlg.run_write(mode="full")
        assert not unchecked_out.ok
        assert sim.write_calls == 0

        # 4. Enable supersession checkbox -> policy enforces full write, backup, ID match, token.
        dlg.allow_supersession_checkbox.setChecked(True)
        pol = dlg.current_policy()
        assert pol.allow_declared_supersession is True
        assert pol.require_rom_id_match is True
        assert pol.require_readback_backup is True
        assert pol.require_confirmation_token is True
        assert pol.backup_dir == tmp_path

        # 5. Recovery policy ignores supersession checkbox completely
        rec_pol = dlg.current_policy(operation="recovery")
        assert rec_pol.allow_declared_supersession is False
        assert rec_pol.require_rom_id_match is False
        assert rec_pol.require_readback_backup is False
        assert rec_pol.require_confirmation_token is False
        rec_confirm = dlg.build_confirm_dialog("recovery")
        assert rec_confirm.confirm_btn.isEnabled()
        rec_confirm.deleteLater()

        # 6. Pre-spliced offline image with stale checksum recalculates cleanly
        # while preserving [0..splice).
        pre_spliced_bad = bytearray(v2_img[:0x1000] + v3_img[0x1000:])
        pre_spliced_bad[0x2000] ^= 0x5A
        dlg.set_target_image(bytes(pre_spliced_bad), rom_definition=v3_def, label="pre_spliced.bin")
        # set_target_image resets supersession checkbox to False
        assert not dlg.allow_supersession_checkbox.isChecked()
        dlg.allow_supersession_checkbox.setChecked(True)
        ok_cs, _cs_txt, _sha8 = dlg.recalculate_target_checksums()
        assert ok_cs is True
        assert dlg._target_image[:0x1000] == v2_img[:0x1000]

        # Restore unspliced V3 image & re-enable checkbox
        dlg.set_target_image(v3_img, rom_definition=v3_def, label="ECU_V3.bin")
        assert not dlg.allow_supersession_checkbox.isChecked()
        dlg.allow_supersession_checkbox.setChecked(True)

        confirm = dlg.build_confirm_dialog("write")
        assert confirm.confirm_btn.isEnabled()
        assert confirm.selected_write_choice() == "full"
        assert confirm.mode_combo is not None
        assert confirm.mode_combo.count() == 1
        assert confirm.supersession_label is not None
        assert "ECU_V2 -> ECU_V3" in confirm.supersession_label.text()
        confirm.deleteLater()

        # 7. ECU swap between Identify and Write is blocked by confirmation token binding!
        alt_sup = RomSupersession(
            source="ECU_V2B",
            target="ECU_V3",
            kind="factory-update",
            mcu="MCU-SIM",
            flash_size=len(v3_img),
            splice_offset=0x1000,
            bootloader_hash_start=0x0000,
            bootloader_hash_end=0x1000,
            required_key32=(0x11223344,),
            allowed_bootloader_sha256=(bl_sha,),
            requires_full_write=True,
        )
        dlg._supersessions[alt_sup.source] = alt_sup
        sim.ecu_id = "ECU_V2B"
        sim.rom_id = "ECU_V2B"
        swap_out = dlg.run_write(mode="full")
        assert not swap_out.ok
        assert "operator_confirmation" in swap_out.error
        assert sim.write_calls == 0

        # Restore identified ECU_V2, re-identify it, and run end-to-end V2 -> V3 full write
        sim.ecu_id = "ECU_V2"
        sim.rom_id = "ECU_V2"
        assert dlg.start_identify() is True
        assert dlg.wait_for_operation() is not None
        outcome = dlg.run_write(mode="full")
        assert outcome.ok, outcome.error
        expected_spliced = v2_img[:0x1000] + v3_img[0x1000:]
        assert sim.rom_bytes == expected_spliced
        # Post-splice ECU baseline reflects actually written spliced bytes (not unspliced V3)
        assert dlg._ecu_baseline_bytes == expected_spliced
        assert dlg._reference_image == expected_spliced
        assert outcome.backup_path is not None and outcome.backup_path.is_file()
        assert "Supersession [OK]" in dlg.log_box.toPlainText()
    finally:
        dlg.cleanup_signals()
        dlg.deleteLater()
