"""Offscreen Qt parity tests between FlashDialog offline audit and FlashStateMachine preflight."""

from __future__ import annotations

import hashlib
import os
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from nulz_studio_sdk import RomImageResolution
from PySide6.QtWidgets import QApplication, QMessageBox

from nulz.flashing import (
    FlashCapabilities,
    FlashEcuIdentity,
    SimulatedFlashProvider,
)
from nulz.plugins.api import FlashRegistry, FlashResult
from nulz.qt_ui.dialogs._flash_dialog_builder import execute_confirmed_write
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.rom import (
    ChecksumLayoutDef,
    RomDefinition,
    RomIdDef,
    Runtime32DomainDef,
    StockPrefixDef,
    Sum16DomainDef,
    materialize_rom_overlay,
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
    provider_id: str = "qt-parity-layout-cs"
    display_name: str = "Qt Parity Layout Checksums"
    aliases: tuple[str, ...] = ("qt-parity-layout-cs",)

    def can_handle(self, definition: RomDefinition) -> bool:
        return definition.checksum_layout is not None

    def verify(self, image: bytes | bytearray, definition: RomDefinition):
        assert definition.checksum_layout is not None
        return verify_checksums(image, definition.checksum_layout)

    def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes:
        assert definition.checksum_layout is not None
        return recalculate_checksums(image, definition.checksum_layout)


class _ParitySimProvider(SimulatedFlashProvider):
    def __init__(
        self,
        initial_rom: bytes,
        *,
        ecu_id: str,
        rom_id: str,
        expected_rom_sizes: tuple[int, ...] | None = None,
        protected_prefix_bytes: int = 0x1000,
        recalc_hook: bool = False,
    ) -> None:
        super().__init__(
            initial_rom,
            provider_id="sim.qt.parity",
            display_name="Simulated Parity Flasher",
            ecu_id=ecu_id,
            rom_id=rom_id,
            mcu="MCU-SIM",
            block_size=0x1000,
            chunk_size=0x1000,
            battery_voltage=12.6,
            write_hardware_qualified=True,
        )
        self._expected_rom_sizes = (
            expected_rom_sizes if expected_rom_sizes is not None else (len(initial_rom),)
        )
        self._protected_prefix_bytes = protected_prefix_bytes
        self._recalc_hook = recalc_hook
        self.recalc_hook_calls = 0

    def capabilities(self) -> FlashCapabilities:
        base = super().capabilities()
        return replace(
            base,
            supports_block_write=True,
            supports_recovery=True,
            expected_rom_sizes=self._expected_rom_sizes,
            protected_prefix_bytes=self._protected_prefix_bytes,
            cal_region_range=(self._protected_prefix_bytes, len(self._memory)),
        )

    def write_rom(self, connection, image: bytes, *, confirmed: bool = False, on_progress=None):
        prot = min(self._protected_prefix_bytes, len(self._memory))
        saved_prefix = bytes(self._memory[:prot])
        res = super().write_rom(connection, image, confirmed=confirmed, on_progress=on_progress)
        self._memory[:prot] = saved_prefix
        return res

    def write_blocks(
        self, connection, image: bytes, blocks, *, confirmed: bool = False, on_progress=None
    ) -> FlashResult:
        prot = min(self._protected_prefix_bytes, len(self._memory))
        saved_prefix = bytes(self._memory[:prot])
        eff_blocks = [b for b in blocks if (b + 1) * self.block_size > prot]
        res = super().write_blocks(
            connection, image, eff_blocks, confirmed=confirmed, on_progress=on_progress
        )
        self._memory[:prot] = saved_prefix
        return res

    def verify_rom(self, connection, image: bytes, *, on_progress=None) -> FlashResult:
        del connection, on_progress
        prot = min(self._protected_prefix_bytes, len(self._memory))
        if bytes(self._memory[prot:]) == bytes(image[prot:]):
            return FlashResult(ok=True, detail="verified writable region")
        return FlashResult(ok=False, detail="writable region mismatch")

    def recalculate_image_checksums(self, image: bytes | bytearray) -> bytes:
        self.recalc_hook_calls += 1
        if not self._recalc_hook:
            return bytes(image)
        buf = bytearray(image)
        buf[0x2400] ^= 0x0A
        return bytes(buf)


def _make_rom(
    rom_id: str,
    *,
    prefix_fill: int,
    body_fill: int,
    size: int = 0x4000,
    splice: int = 0x1000,
    writable_covers_prefix: bool = False,
) -> tuple[bytes, ChecksumLayoutDef, RomDefinition]:
    id_off = 0x1100
    buf = bytearray(size)
    for idx in range(splice):
        buf[idx] = (prefix_fill + idx * 3) & 0xFF
    for idx in range(splice, size):
        buf[idx] = (body_fill + idx * 5) & 0xFF
    buf[id_off : id_off + len(rom_id)] = rom_id.encode("latin-1")

    main_start = 0x0000 if writable_covers_prefix else splice
    boot = Sum16DomainDef("sum16_boot", 0x0FFE, 0x0000, splice, frozenset({0x0FFE}))
    cal = Sum16DomainDef(
        "sum16_cal", size - 0x10, main_start, size - 0x0E, frozenset({size - 0x10})
    )
    rt = Runtime32DomainDef(
        "rt32",
        size - 0x04,
        size - 0x08,
        main_start,
        size,
        frozenset({size - 0x08, size - 0x04}),
    )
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
        code_layout_id=f"layout_{rom_id.lower()}",
        checksum_layout_id=f"cs_{rom_id.lower()}",
        tables=(),
    )
    return img, layout, rom_def


def test_flash_dialog_rom_id_audit_blocks_unverified_resolution_matching_preflight(
    tmp_path: Path,
) -> None:
    _ensure_qapp()
    base_img, base_layout, base_def = _make_rom("ECU_V2", prefix_fill=0x11, body_fill=0x22)
    var_buf = bytearray(base_img)
    var_buf[0x1100:0x1106] = b"ECU_VA"
    var_buf[0x2200] ^= 0x33
    variant_img = recalculate_checksums(bytes(var_buf), base_layout)
    ecu_variant_buf = bytearray(variant_img)
    ecu_variant_buf[0x2200] ^= 0x01
    ecu_variant_img = recalculate_checksums(bytes(ecu_variant_buf), base_layout)

    valid_res = RomImageResolution(
        match_kind="calibration_variant",
        code_layout_id=base_def.code_layout_id,
        checksum_layout_id=base_def.checksum_layout_id,
        base_definition=base_def,
        base_xmlid="ECU_V2",
    )
    var_def = materialize_rom_overlay(base_def, valid_res)

    sim = _ParitySimProvider(ecu_variant_img, ecu_id="ECU_VA", rom_id="ECU_VA")
    reg = FlashRegistry((sim,))
    cs_reg = ChecksumRegistry((_LayoutCsProvider(),))

    dlg = FlashDialog(
        reg,
        checksum_registry=cs_reg,
        connection_factory=lambda _prov: object(),
        active_rom_bytes=variant_img,
        active_rom_original_bytes=ecu_variant_img,
        active_rom_definition=var_def,
        active_rom_resolution=None,
        active_rom_label="ECU_VA_unverified.bin",
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        # 1. Missing resolution blocks write immediately (even before Identify ECU),
        #    while leaving recovery unblocked (is_recovery=True skips rom_id_match).
        assert dlg._last_rom_id_blocker
        assert "no matching verified RomImageResolution supplied" in dlg._last_rom_id_blocker
        assert dlg._last_rom_id_mismatch is False
        assert not dlg.check_id_badge.isHidden()
        assert "mismatch" in dlg.check_id_badge.text().lower()

        unver_confirm = dlg.build_confirm_dialog("write")
        assert unver_confirm.confirm_btn.isEnabled() is False
        assert "RomImageResolution" in unver_confirm.blockers_label.text()
        with mock.patch.object(QMessageBox, "warning") as warn_mock:
            execute_confirmed_write(dlg, unver_confirm)
        assert warn_mock.call_count == 1
        assert sim.write_calls == 0
        unver_confirm.deleteLater()

        rec_confirm = dlg.build_confirm_dialog("recovery")
        assert rec_confirm.confirm_btn.isEnabled() is True
        rec_confirm.deleteLater()

        # 2. Even after Identify ECU reports matching embedded ID ("ECU_VA"), missing resolution
        #    remains hard-blocked in both FlashDialog and FlashStateMachine preflight.
        assert dlg.start_identify() is True
        ident = dlg.wait_for_operation()
        assert isinstance(ident, FlashEcuIdentity)
        assert ident.rom_id == "ECU_VA"
        assert dlg._last_rom_id_blocker
        assert dlg._last_rom_id_mismatch is False
        assert not dlg.check_id_badge.isHidden()

        id_confirm = dlg.build_confirm_dialog("write")
        assert id_confirm.confirm_btn.isEnabled() is False
        id_confirm.deleteLater()

        pf_out = dlg.run_write(mode="full", allow_rom_id_mismatch=True)
        assert pf_out.ok is False
        assert pf_out.preflight is not None
        assert "rom_id_match" in {c.code for c in pf_out.preflight.blocking_failures}

        # 3. Mismatched resolution also stays blocked; valid resolution unblocks write cleanly.
        wrong_res = RomImageResolution(
            match_kind="calibration_variant",
            code_layout_id="wrong_layout",
            base_xmlid="ECU_V2",
        )
        dlg.set_target_image(
            variant_img,
            rom_definition=var_def,
            rom_resolution=wrong_res,
            reference_image=ecu_variant_img,
            label="ECU_VA_wrong_res.bin",
        )
        assert dlg._last_rom_id_blocker
        assert dlg.build_confirm_dialog("write").confirm_btn.isEnabled() is False

        dlg.set_target_image(
            variant_img,
            rom_definition=var_def,
            rom_resolution=valid_res,
            reference_image=ecu_variant_img,
            label="ECU_VA_verified.bin",
        )
        assert dlg._last_rom_id_blocker == ""
        assert dlg._last_rom_id_mismatch is False
        assert dlg.check_id_badge.isHidden()
        ok_confirm = dlg.build_confirm_dialog("write")
        assert ok_confirm.confirm_btn.isEnabled() is True
        ok_confirm.deleteLater()

        ok_out = dlg.run_write(mode="block", reference_image=ecu_variant_img)
        assert ok_out.ok is True, ok_out.error

        # 4. Verified resolution with blank embedded ROM ID blocks in both dialog and preflight.
        blank_buf = bytearray(variant_img)
        blank_buf[0x1100:0x1106] = b"\x00" * 6
        blank_img = recalculate_checksums(bytes(blank_buf), base_layout)
        dlg.set_target_image(
            blank_img,
            rom_definition=var_def,
            rom_resolution=valid_res,
            reference_image=ecu_variant_img,
            label="ECU_VA_blank.bin",
        )
        assert "no readable embedded ROM ID" in dlg._last_rom_id_blocker
        assert not dlg.check_id_badge.isHidden()
        assert "unreadable" in dlg.check_id_badge.text().lower()
        blank_confirm = dlg.build_confirm_dialog("write")
        assert blank_confirm.confirm_btn.isEnabled() is False
        blank_confirm.deleteLater()
        blank_out = dlg.run_write(mode="full", allow_rom_id_mismatch=True)
        assert blank_out.ok is False
        assert blank_out.preflight is not None
        assert "rom_id_match" in {c.code for c in blank_out.preflight.blocking_failures}
    finally:
        dlg.cleanup_signals()
        dlg.deleteLater()


def test_flash_dialog_size_audit_blocks_rom_definition_file_size_mismatch(
    tmp_path: Path,
) -> None:
    _ensure_qapp()
    img_4k, _layout, base_def = _make_rom("ECU_4K", prefix_fill=0x11, body_fill=0x22, size=0x4000)
    wrong_size_def = replace(
        base_def,
        rom_id=replace(base_def.rom_id, file_size=0x2000),
    )
    wildcard_def = replace(
        base_def,
        rom_id=replace(base_def.rom_id, file_size=0),
    )

    sim = _ParitySimProvider(
        img_4k,
        ecu_id="ECU_4K",
        rom_id="ECU_4K",
        expected_rom_sizes=(0x2000, 0x4000),
    )
    reg = FlashRegistry((sim,))
    cs_reg = ChecksumRegistry((_LayoutCsProvider(),))

    dlg = FlashDialog(
        reg,
        checksum_registry=cs_reg,
        connection_factory=lambda _prov: object(),
        active_rom_bytes=img_4k,
        active_rom_definition=wrong_size_def,
        active_rom_label="ECU_4K.bin",
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        assert dlg._last_size_ok is False
        assert "8 KB" in dlg._last_size_blocker
        assert "ECU_4K" in dlg._last_size_blocker
        assert "Size mismatch" in dlg.check_size_badge.text()

        for op in ("write", "recovery"):
            cdlg = dlg.build_confirm_dialog(op)
            try:
                assert cdlg.confirm_btn.isEnabled() is False
                assert "ROM size mismatch" in cdlg.blockers_label.text()
            finally:
                cdlg.deleteLater()

        pf_out = dlg.run_write(mode="full")
        assert pf_out.ok is False
        assert pf_out.preflight is not None
        assert "image_size_match" in {c.code for c in pf_out.preflight.blocking_failures}

        # Wildcard file_size=0 clears the definition size blocker.
        dlg.set_target_image(img_4k, rom_definition=wildcard_def, label="ECU_4K_wild.bin")
        assert dlg._last_size_ok is True
        assert dlg._last_size_blocker == ""
        assert dlg.check_size_badge.text() == "Size: 16 KB"
    finally:
        dlg.cleanup_signals()
        dlg.deleteLater()


def test_flash_dialog_recalculate_fallback_checksum_layout_preserves_protected_prefix(
    tmp_path: Path,
) -> None:
    _ensure_qapp()
    v2_img, _v2_layout, _v2_def = _make_rom("ECU_V2", prefix_fill=0x11, body_fill=0x22)
    v9_img, _v9_layout, v9_def = _make_rom(
        "ECU_V9", prefix_fill=0x77, body_fill=0x33, writable_covers_prefix=True
    )

    pre_spliced = bytearray(v2_img[:0x1000] + v9_img[0x1000:])
    pre_spliced[0x0FFE] ^= 0xFF
    pre_spliced[0x2000] ^= 0x5A
    orig_prefix = bytes(pre_spliced[:0x1000])

    sim = _ParitySimProvider(
        v2_img,
        ecu_id="ECU_V9",
        rom_id="ECU_V9",
        protected_prefix_bytes=0x1000,
        recalc_hook=True,
    )
    reg = FlashRegistry((sim,))
    # Empty ChecksumRegistry forces the rom_def.checksum_layout fallback branch in _recalc_bytes.
    empty_cs_reg = ChecksumRegistry(())

    dlg = FlashDialog(
        reg,
        checksum_registry=empty_cs_reg,
        connection_factory=lambda _prov: object(),
        active_rom_bytes=bytes(pre_spliced),
        active_rom_definition=v9_def,
        active_rom_label="ECU_V9_spliced.bin",
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        assert dlg._last_checksum_valid is False
        assert dlg._last_checksum_source == "definition"
        assert dlg._can_recalculate_checksums() is True
        assert dlg.fix_checksums_btn.isHidden() is False

        ok_cs, _cs_txt, sha8 = dlg.recalculate_target_checksums()
        assert ok_cs is True
        assert sha8
        assert sim.recalc_hook_calls == 1
        assert dlg._target_image[:0x1000] == orig_prefix
        assert dlg._last_checksum_valid is True
        assert dlg.fix_checksums_btn.isHidden() is True

        confirm = dlg.build_confirm_dialog("write")
        assert confirm.confirm_btn.isEnabled() is True
        confirm.deleteLater()

        write_out = dlg.run_write(mode="full")
        assert write_out.ok is True, write_out.error
    finally:
        dlg.cleanup_signals()
        dlg.deleteLater()
