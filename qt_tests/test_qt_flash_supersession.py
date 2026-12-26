"""Headless Qt UI tests for advisory compatibility warnings and cross-flash confirmation (#40)."""

from __future__ import annotations

import hashlib
import os
from typing import TYPE_CHECKING
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QLabel

from nulz.flashing import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashSessionOutcome,
    SimulatedFlashProvider,
)
from nulz.plugins.api import FlashRegistry, FlashResult
from nulz.qt_ui.dialogs.flash_dialog import FlashConfirmDialog, FlashDialog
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


class _SimCrossFlashProvider(SimulatedFlashProvider):
    def __init__(
        self,
        initial_rom: bytes,
        *,
        ecu_id: str,
        rom_id: str,
        cal_end: int = 0x4000,
    ) -> None:
        super().__init__(
            initial_rom,
            provider_id="sim.crossflash",
            display_name="Simulated Cross-Flash Flasher",
            ecu_id=ecu_id,
            rom_id=rom_id,
            mcu="MCU-SIM",
            block_size=0x1000,
            chunk_size=0x1000,
            write_hardware_qualified=True,
        )
        self._cal_end = cal_end
        self.write_rom_calls = 0
        self.write_blocks_direct_calls = 0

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
            cal_region_range=(0x1000, self._cal_end),
        )

    def identify_ecu(self, connection=None) -> FlashEcuIdentity:
        return FlashEcuIdentity(
            ecu_id=self.ecu_id,
            rom_id=self.rom_id,
            mcu=self.mcu,
            rom_size=len(self._memory),
            protocol="simulated",
            battery_voltage=12.6,
            in_bootloader=self.corrupted,
            extra={"key32": "0x11223344"},
        )

    def _write_protected_blocks(
        self, connection, image, blocks, *, confirmed=False, on_progress=None
    ) -> FlashResult:
        prot = min(0x1000, len(self._memory))
        saved_prefix = bytes(self._memory[:prot])
        eff_blocks = [b for b in blocks if (b + 1) * self.block_size > prot]
        res = super().write_blocks(
            connection, image, eff_blocks, confirmed=confirmed, on_progress=on_progress
        )
        self._memory[:prot] = saved_prefix
        return res

    def write_blocks(self, connection, image, blocks, *, confirmed=False, on_progress=None):
        self.write_blocks_direct_calls += 1
        prot = min(0x1000, len(self._memory))
        block_list = list(blocks)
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
    ):
        self.write_rom_calls += 1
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
        prot = min(0x1000, len(self._memory))
        saved_prefix = bytes(self._memory[:prot])
        res = super().recover_ecu(
            connection, backup_image, confirmed=confirmed, on_progress=on_progress
        )
        self._memory[:prot] = saved_prefix
        return res

    def verify_rom(self, connection, image: bytes, *, on_progress=None) -> FlashResult:
        prot = min(0x1000, len(self._memory))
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


def test_flash_dialog_advisory_supersession_cross_flash_and_recovery(tmp_path: Path) -> None:
    _ensure_qapp()
    v2_img, v2_def = _make_rom("ECU_V2", prefix_fill=0x11, body_fill=0x22)
    v3_img, v3_def = _make_rom("ECU_V3", prefix_fill=0x99, body_fill=0x55)
    v9_img, v9_def = _make_rom("ECU_V9", prefix_fill=0x77, body_fill=0x33)
    sup = RomSupersession(
        source="ECU_V2",
        target="ECU_V3",
        kind="factory-update",
        mcu="MCU-SIM",
        flash_size=len(v3_img),
        trim_scope="Sedan 5AT",
        tcm_pairing_note="Verify TCM pairing.",
        notes="Known factory upgrade path.",
    )
    sim = _SimCrossFlashProvider(v2_img, ecu_id="ECU_V2", rom_id="ECU_V2")
    reg = FlashRegistry((sim,))
    cs_reg = ChecksumRegistry((_LayoutCsProvider(),))

    dlg = FlashDialog(
        reg,
        checksum_registry=cs_reg,
        connection_factory=lambda _prov: object(),
        active_rom_bytes=v2_img,
        active_rom_original_bytes=v2_img,
        active_rom_definition=v2_def,
        active_rom_label="ECU_V2.bin",
        supersessions={sup.source: sup},
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        # 1. Legacy supersession checkbox & confirmation token UI are removed; policy defaults safe.
        assert not hasattr(dlg, "allow_supersession_checkbox")
        pol_default = dlg.current_policy()
        assert pol_default.allow_rom_id_mismatch is False
        assert pol_default.require_readback_backup is False
        assert pol_default.require_confirmation_token is False

        # 2. Matching ROM ID: Cal-Only / block mode is offered and no cross-flash label is shown.
        tuned_v2_buf = bytearray(v2_img)
        tuned_v2_buf[0x2000] ^= 0x3C
        assert v2_def.checksum_layout is not None
        tuned_v2 = recalculate_checksums(bytes(tuned_v2_buf), v2_def.checksum_layout)
        dlg.set_target_image(
            tuned_v2,
            rom_definition=v2_def,
            reference_image=v2_img,
            label="ECU_V2_tuned.bin",
        )
        assert dlg.start_identify() is True
        ident = dlg.wait_for_operation()
        assert isinstance(ident, FlashEcuIdentity)
        assert ident.rom_id == "ECU_V2"
        assert dlg.check_id_badge.isHidden()
        assert dlg.supersession_detail_label.isHidden()

        match_confirm = dlg.build_confirm_dialog("write")
        assert match_confirm.confirm_btn.isEnabled()
        assert match_confirm.cross_flash_label is None
        assert match_confirm.selected_write_choice() == "block_ref"
        assert match_confirm.mode_combo is not None
        assert match_confirm.mode_combo.count() == 2
        match_confirm.deleteLater()

        # 3. Known supersession pair (ECU_V2 -> ECU_V3): advisory notes shown, Full Write enforced,
        #    no allowlist blocker, and operator confirmation executes full write without backup.
        dlg.set_target_image(
            v3_img,
            rom_definition=v3_def,
            reference_image=v2_img,
            label="ECU_V3.bin",
        )
        assert not dlg.supersession_detail_label.isHidden()
        assert "ECU_V2 -> ECU_V3" in dlg.supersession_detail_label.text()
        assert "Sedan 5AT" in dlg.supersession_detail_label.text()
        assert "Verify TCM pairing." in dlg.supersession_detail_label.text()
        assert "Known factory upgrade path." in dlg.supersession_detail_label.text()

        # Direct call without allow_rom_id_mismatch=True still fails closed by default.
        blocked_out = dlg.run_write(mode="full")
        assert not blocked_out.ok
        assert sim.write_calls == 0

        known_confirm = dlg.build_confirm_dialog("write")
        assert known_confirm.confirm_btn.isEnabled()
        assert known_confirm.cross_flash_label is not None
        assert "ECU_V2 -> ECU_V3" in known_confirm.cross_flash_label.text()
        assert "Sedan 5AT" in known_confirm.cross_flash_label.text()
        assert "Verify TCM pairing." in known_confirm.cross_flash_label.text()
        assert known_confirm.mode_combo is not None
        assert known_confirm.mode_combo.count() == 1
        assert known_confirm.selected_write_choice() == "full"
        known_confirm.deleteLater()

        # Confirming via Write button triggers full write with allow_rom_id_mismatch=True.
        with mock.patch.object(
            FlashConfirmDialog, "exec", return_value=QDialog.DialogCode.Accepted
        ):
            dlg._on_write_clicked()
            outcome_v3 = dlg.wait_for_operation()
        assert isinstance(outcome_v3, FlashSessionOutcome)
        assert outcome_v3.ok, outcome_v3.error
        assert sim.write_rom_calls == 1
        assert sim.write_blocks_direct_calls == 0
        assert outcome_v3.backup_path is None
        assert sim.rom_bytes[:0x1000] == v2_img[:0x1000]
        assert sim.rom_bytes[0x1000:] == v3_img[0x1000:]
        assert "Cross-Flash [INFO]" in dlg.log_box.toPlainText()
        # Stale pre-flash ECU_V2 identity and baseline were cleared after live cross-flash
        # on a provider with protected_prefix_bytes > 0.
        assert dlg.ecu_id_badge.text() == "ECU: Not probed"
        assert dlg._reference_image is None
        assert dlg._ecu_baseline_bytes is None

        # 4. Arbitrary cross-flash (ECU_V3 -> ECU_V9, NOT in supersessions): clear warning +
        #    Full Write enforcement + checksum recalculation preserving protected prefix.
        sim.ecu_id = "ECU_V3"
        sim.rom_id = "ECU_V3"
        assert dlg.start_identify() is True
        assert dlg.wait_for_operation() is not None

        # Pre-spliced offline image with stale checksum recalculates cleanly while keeping prefix.
        pre_spliced_bad = bytearray(v2_img[:0x1000] + v9_img[0x1000:])
        pre_spliced_bad[0x2000] ^= 0x5A
        dlg.set_target_image(
            bytes(pre_spliced_bad),
            rom_definition=v9_def,
            reference_image=v3_img,
            label="ECU_V9_custom.bin",
        )
        bad_cs_confirm = dlg.build_confirm_dialog("write")
        assert not bad_cs_confirm.confirm_btn.isEnabled()
        assert "checksum" in bad_cs_confirm.blockers_label.text().lower()
        bad_cs_confirm.deleteLater()

        ok_cs, _cs_txt, _sha8 = dlg.recalculate_target_checksums()
        assert ok_cs is True
        assert dlg._target_image[:0x1000] == v2_img[:0x1000]

        dlg.set_target_image(
            v9_img, rom_definition=v9_def, reference_image=v3_img, label="ECU_V9.bin"
        )
        assert not dlg.supersession_detail_label.isHidden()
        assert "ECU_V3 -> ECU_V9" in dlg.supersession_detail_label.text()
        assert "compatibility catalog" in dlg.supersession_detail_label.text()

        unknown_confirm = dlg.build_confirm_dialog("write")
        assert unknown_confirm.confirm_btn.isEnabled()
        assert unknown_confirm.cross_flash_label is not None
        assert "ECU_V3 -> ECU_V9" in unknown_confirm.cross_flash_label.text()
        assert "compatibility catalog" in unknown_confirm.warnings_label.text()
        assert unknown_confirm.mode_combo is not None
        assert unknown_confirm.mode_combo.count() == 1
        assert unknown_confirm.selected_write_choice() == "full"
        unknown_confirm.deleteLater()

        with mock.patch.object(
            FlashConfirmDialog, "exec", return_value=QDialog.DialogCode.Accepted
        ):
            dlg._on_write_clicked()
            outcome_v9 = dlg.wait_for_operation()
        assert isinstance(outcome_v9, FlashSessionOutcome)
        assert outcome_v9.ok, outcome_v9.error
        assert sim.write_rom_calls == 2
        assert sim.rom_bytes[:0x1000] == v2_img[:0x1000]
        assert sim.rom_bytes[0x1000:] == v9_img[0x1000:]
        assert dlg._reference_image is None
        assert dlg._ecu_baseline_bytes is None
        assert "Cross-Flash [WARNING]" in dlg.log_box.toPlainText()

        # 5. Bootloader mode blocks normal write in UI and preflight, while Recovery passes.
        sim.ecu_id = "ECU_V9"
        sim.rom_id = "ECU_V9"
        sim.corrupted = True
        assert dlg.start_identify() is True
        assert dlg.wait_for_operation() is not None

        dlg.set_target_image(v2_img, rom_definition=v2_def, label="ECU_V2_stock.bin")
        boot_write_confirm = dlg.build_confirm_dialog("write")
        assert not boot_write_confirm.confirm_btn.isEnabled()
        assert "bootloader" in boot_write_confirm.blockers_label.text().lower()
        assert "recover ecu" in boot_write_confirm.blockers_label.text().lower()
        boot_write_confirm.deleteLater()

        boot_write_out = dlg.run_write(mode="full", allow_rom_id_mismatch=True)
        assert not boot_write_out.ok
        assert boot_write_out.preflight is not None
        assert "ecu_mode" in {c.code for c in boot_write_out.preflight.blocking_failures}

        rec_pol = dlg.current_policy(operation="recovery")
        assert rec_pol.require_rom_id_match is False
        assert rec_pol.allow_rom_id_mismatch is False
        assert rec_pol.require_readback_backup is False
        assert rec_pol.require_confirmation_token is False

        rec_confirm = dlg.build_confirm_dialog("recovery")
        assert rec_confirm.confirm_btn.isEnabled()
        assert rec_confirm.cross_flash_label is None
        rec_confirm.deleteLater()

        rec_out = dlg.run_recovery(backup_image=v2_img)
        assert rec_out.ok, rec_out.error
        assert not sim.corrupted
        assert sim.rom_bytes == v2_img
    finally:
        dlg.cleanup_signals()
        dlg.deleteLater()


def test_flash_dialog_empty_ecu_rom_id_and_toctou_protection(tmp_path: Path) -> None:
    _ensure_qapp()
    v2_img, _v2_def = _make_rom("ECU_V2", prefix_fill=0x11, body_fill=0x22)
    v3_img, v3_def = _make_rom("ECU_V3", prefix_fill=0x99, body_fill=0x55)
    sim = _SimCrossFlashProvider(v2_img, ecu_id="", rom_id="")
    reg = FlashRegistry((sim,))
    cs_reg = ChecksumRegistry((_LayoutCsProvider(),))

    dlg = FlashDialog(
        reg,
        checksum_registry=cs_reg,
        connection_factory=lambda _prov: object(),
        active_rom_bytes=v3_img,
        active_rom_definition=v3_def,
        active_rom_label="ECU_V3.bin",
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        # 1. Empty ECU ROM ID (not in bootloader) with a loaded RomDefinition surfaces as
        #    a cross-flash warning + forced full write rather than a dead-end blocker.
        assert dlg.start_identify() is True
        assert dlg.wait_for_operation() is not None
        assert dlg._last_rom_id_mismatch is True
        assert not dlg.supersession_detail_label.isHidden()
        assert "ECU_V3" in dlg.supersession_detail_label.text()

        empty_confirm = dlg.build_confirm_dialog("write")
        assert empty_confirm.confirm_btn.isEnabled()
        assert empty_confirm.cross_flash_label is not None
        assert "unknown ECU -> ECU_V3" in empty_confirm.cross_flash_label.text()
        assert empty_confirm.selected_write_choice() == "full"
        assert empty_confirm.mode_combo is not None
        assert empty_confirm.mode_combo.count() == 1
        empty_confirm.deleteLater()

        with mock.patch.object(
            FlashConfirmDialog, "exec", return_value=QDialog.DialogCode.Accepted
        ):
            dlg._on_write_clicked()
            empty_out = dlg.wait_for_operation()
        assert isinstance(empty_out, FlashSessionOutcome)
        assert empty_out.ok, empty_out.error
        assert sim.write_rom_calls == 1
        assert sim.rom_bytes[:0x1000] == v2_img[:0x1000]
        assert sim.rom_bytes[0x1000:] == v3_img[0x1000:]

        # 2. TOCTOU protection: Identify reports ECU_V2, user confirms V2 -> V3, but the ECU
        #    on the bus changes to ECU_X9 before write begins -> live preflight blocks.
        sim.ecu_id = "ECU_V2"
        sim.rom_id = "ECU_V2"
        assert dlg.start_identify() is True
        assert dlg.wait_for_operation() is not None
        assert dlg._last_ecu_rom_id == "ECU_V2"

        sim.ecu_id = "ECU_X9"
        sim.rom_id = "ECU_X9"
        with mock.patch.object(
            FlashConfirmDialog, "exec", return_value=QDialog.DialogCode.Accepted
        ):
            dlg._on_write_clicked()
            toctou_out = dlg.wait_for_operation()
        assert isinstance(toctou_out, FlashSessionOutcome)
        assert not toctou_out.ok
        assert toctou_out.preflight is not None
        assert "rom_id_match" in {c.code for c in toctou_out.preflight.blocking_failures}
        # 3. After cross-flash (ECU holds V2[:0x1000] + V3[0x1000:] and reports ECU_V3),
        #    editing a calibration byte in V3.bin offers fast Calibrations-only block_ref mode
        #    despite differing protected prefix [:0x1000] and executes block write cleanly.
        sim.ecu_id = "ECU_V3"
        sim.rom_id = "ECU_V3"
        assert dlg.start_identify() is True
        assert dlg.wait_for_operation() is not None
        ecu_after_cf = bytes(sim.rom_bytes)
        assert ecu_after_cf[:0x1000] == v2_img[:0x1000]
        assert ecu_after_cf[0x1000:] == v3_img[0x1000:]

        tuned_v3_buf = bytearray(v3_img)
        tuned_v3_buf[0x2200] ^= 0x55
        assert v3_def.checksum_layout is not None
        tuned_v3 = recalculate_checksums(bytes(tuned_v3_buf), v3_def.checksum_layout)
        dlg.set_target_image(
            tuned_v3,
            rom_definition=v3_def,
            reference_image=ecu_after_cf,
            label="ECU_V3_tuned.bin",
        )
        cal_confirm = dlg.build_confirm_dialog("write")
        assert cal_confirm.confirm_btn.isEnabled()
        assert cal_confirm.cross_flash_label is None
        assert cal_confirm.selected_write_choice() == "block_ref"
        assert cal_confirm.mode_combo is not None
        assert cal_confirm.mode_combo.count() == 2
        cal_confirm.deleteLater()

        with mock.patch.object(
            FlashConfirmDialog, "exec", return_value=QDialog.DialogCode.Accepted
        ):
            dlg._on_write_clicked()
            cal_out = dlg.wait_for_operation()
        assert isinstance(cal_out, FlashSessionOutcome)
        assert cal_out.ok, cal_out.error
        assert sim.write_blocks_direct_calls == 1
        assert cal_out.blocks_written == (2, 3)
        assert sim.rom_bytes[:0x1000] == v2_img[:0x1000]
        assert sim.rom_bytes[0x1000:] == tuned_v3[0x1000:]
    finally:
        dlg.cleanup_signals()
        dlg.deleteLater()


def test_confirm_dialog_detects_code_diff_beyond_truncated_diff_regions(tmp_path: Path) -> None:
    _ensure_qapp()
    from nulz.flashing import compare_rom_images

    base = bytes((i * 13 + 7) & 0xFF for i in range(0x5000))
    sim = _SimCrossFlashProvider(base, ecu_id="ECU_SPLIT", rom_id="ECU_SPLIT", cal_end=0x4000)
    reg = FlashRegistry((sim,))
    dlg = FlashDialog(
        reg,
        connection_factory=lambda _prov: object(),
        active_rom_bytes=base,
        active_rom_original_bytes=base,
        active_rom_label="base.bin",
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        # 1. >256 fragmented edits strictly inside cal_range [0x1000..0x4000) (+ protected prefix
        #    mismatch) fills diff_regions and sets truncated=True, yet still allows block_ref.
        cal_only_buf = bytearray(base)
        cal_only_buf[0x0100] ^= 0xFF
        for i in range(300):
            cal_only_buf[0x1200 + i * 2] ^= 0x55
        cal_only = bytes(cal_only_buf)

        cmp_cal = compare_rom_images(base, cal_only, block_size=0x1000, ignore_prefix_bytes=0x1000)
        assert cmp_cal.diff_regions_truncated is True

        dlg.set_target_image(cal_only, reference_image=base, label="cal_many.bin")
        confirm_cal = dlg.build_confirm_dialog("write")
        assert confirm_cal.selected_write_choice() == "block_ref"
        assert confirm_cal.mode_combo is not None
        assert confirm_cal.mode_combo.count() == 2
        confirm_cal.deleteLater()

        # 2. Same >256 fragmented cal edits PLUS a single-byte code edit >= cal_end (0x4200):
        #    diff_regions omits 0x4200 due to truncation, but confirm dialog must require full!
        with_code_buf = bytearray(cal_only)
        with_code_buf[0x4200] ^= 0xAA
        with_code = bytes(with_code_buf)

        cmp_code = compare_rom_images(
            base, with_code, block_size=0x1000, ignore_prefix_bytes=0x1000
        )
        assert cmp_code.diff_regions_truncated is True
        assert all(r.offset + r.length <= 0x4000 for r in cmp_code.diff_regions)

        dlg.set_target_image(with_code, reference_image=base, label="cal_plus_code.bin")
        confirm_code = dlg.build_confirm_dialog("write")
        assert confirm_code.selected_write_choice() == "full"
        assert confirm_code.mode_combo is not None
        assert confirm_code.mode_combo.count() == 1
        assert any(
            "outside calibration area" in lbl.text() for lbl in confirm_code.findChildren(QLabel)
        )
        confirm_code.deleteLater()
    finally:
        dlg.cleanup_signals()
        dlg.deleteLater()


def test_read_cross_flash_identify_does_not_fallback_to_stale_last_read_bytes(
    tmp_path: Path,
) -> None:
    _ensure_qapp()
    v2_img, _v2_def = _make_rom("ECU_V2", prefix_fill=0x11, body_fill=0x22)
    v3_img, v3_def = _make_rom("ECU_V3", prefix_fill=0x99, body_fill=0x55)
    sim = _SimCrossFlashProvider(v2_img, ecu_id="ECU_V2", rom_id="ECU_V2")
    reg = FlashRegistry((sim,))
    cs_reg = ChecksumRegistry((_LayoutCsProvider(),))
    opened_readbacks: list[tuple[bytes, Path | None]] = []

    dlg = FlashDialog(
        reg,
        checksum_registry=cs_reg,
        connection_factory=lambda _prov: object(),
        on_rom_read=lambda data, path: opened_readbacks.append((data, path)),
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        # 1. Read ECU_V2 backup -> sets _last_read_bytes, _reference_image, _ecu_baseline_bytes.
        read_path = tmp_path / "ecu_v2_readback.bin"
        read_out = dlg.run_read(read_path)
        assert read_out.ok, read_out.error
        assert dlg._last_read_bytes == v2_img
        assert dlg._ecu_baseline_bytes == v2_img
        assert dlg.open_readback_btn.isEnabled()

        # 2. Load ECU_V3 (without editor reference) and execute live cross-flash V2 -> V3.
        dlg.set_target_image(
            v3_img,
            rom_definition=v3_def,
            reference_image=None,
            label="ECU_V3.bin",
        )
        with mock.patch.object(
            FlashConfirmDialog, "exec", return_value=QDialog.DialogCode.Accepted
        ):
            dlg._on_write_clicked()
            cf_out = dlg.wait_for_operation()
        assert isinstance(cf_out, FlashSessionOutcome)
        assert cf_out.ok, cf_out.error
        assert dlg._reference_image is None
        assert dlg._ecu_baseline_bytes is None
        # _last_read_bytes remains intact so the user can still open the pre-flash backup.
        assert dlg._last_read_bytes == v2_img
        assert dlg.open_readback_btn.isEnabled()
        dlg._on_open_readback_clicked()
        assert len(opened_readbacks) == 1
        assert opened_readbacks[0][0] == v2_img

        # 3. Identify new ECU_V3 identity -> _best_reference_for_target() must NOT fall back to
        #    the stale pre-cross-flash _last_read_bytes (ECU_V2).
        sim.ecu_id = "ECU_V3"
        sim.rom_id = "ECU_V3"
        assert dlg.start_identify() is True
        assert dlg.wait_for_operation() is not None
        assert dlg._last_rom_id_mismatch is False
        assert dlg._best_reference_for_target() is None

        confirm = dlg.build_confirm_dialog("write")
        assert confirm.selected_write_choice() == "full"
        assert confirm.mode_combo is not None
        assert confirm.mode_combo.count() == 1
        assert any("Read ROM first" in lbl.text() for lbl in confirm.findChildren(QLabel))
        confirm.deleteLater()
    finally:
        dlg.cleanup_signals()
        dlg.deleteLater()


def test_log_compare_report_respects_protected_prefix_and_log_summary_flag() -> None:
    """Direct log_compare_report logs writable-identical note unless already logged via progress."""
    from types import SimpleNamespace

    from nulz.flashing import FlashCapabilities, compare_rom_images
    from nulz.qt_ui.dialogs._flash_dialog_ui import log_compare_report

    ecu_img = bytearray(b"\x11" * 0x2000)
    target_img = bytearray(ecu_img)
    target_img[0x0010] ^= 0xFF
    report = compare_rom_images(
        bytes(ecu_img),
        bytes(target_img),
        block_size=0x1000,
        ignore_prefix_bytes=0x1000,
    )
    assert report.identical is True
    assert report.ecu_sha256 != report.image_sha256

    class _FakeProvider:
        def capabilities(self) -> FlashCapabilities:
            return FlashCapabilities(protected_prefix_bytes=0x1000)

    lines_with_summary: list[str] = []
    dlg_with_summary = SimpleNamespace(
        _append_log=lines_with_summary.append,
        selected_provider=_FakeProvider,
    )
    log_compare_report(dlg_with_summary, report, log_summary=True)  # ty: ignore[invalid-argument-type]
    assert len(lines_with_summary) == 2
    assert "Compare: ECU" in lines_with_summary[0]
    assert "Writable flash [0x1000..end] is identical" in lines_with_summary[1]

    lines_no_summary: list[str] = []
    dlg_no_summary = SimpleNamespace(
        _append_log=lines_no_summary.append,
        selected_provider=_FakeProvider,
    )
    log_compare_report(dlg_no_summary, report, log_summary=False)  # ty: ignore[invalid-argument-type]
    assert len(lines_no_summary) == 1
    assert "Compare: ECU" in lines_no_summary[0]
