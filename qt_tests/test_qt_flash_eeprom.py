"""Headless Qt UI tests for capability-driven Serial EEPROM Read/Write and Reboot in FlashDialog."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from nulz import logfile
from nulz.flashing.simulator import SimulatedFlashProvider
from nulz.flashing.types import FlashAbortedError, FlashCapabilities, FlashState
from nulz.flashing.utils import save_atomic_backup
from nulz.plugins.api import FlashRegistry, FlashResult
from nulz.qt_ui.dialogs.flash_dialog import (
    EepromWriteConfirmDialog,
    FlashDialog,
)
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.rom.checksums import ChecksumDomainStatus, ChecksumReport
from nulz.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
    TransportRegistry,
)

if TYPE_CHECKING:
    from collections.abc import Callable

EEP_TOTAL_SIZE = 4096
EEP_PAGE_SIZE = 32
CAPABLE_PROVIDER_ID = "sim.eeprom_capable"
ROM_SIZE = 0x40000  # 256 KiB synthetic ROM
PROTECTED_PREFIX = 0x4000
CAL_RANGE = (0x4000, 0x20000)


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    return app


def _build_synthetic_rom(size: int = ROM_SIZE, *, tag: bytes = b"SYNROM01") -> bytearray:
    buf = bytearray((i * 17 + 3) & 0xFF for i in range(size))
    buf[0x100 : 0x100 + len(tag)] = tag
    _stamp_sum16(buf)
    return buf


def _compute_sum16(image: bytes | bytearray, start: int, end: int, field: int) -> int:
    total = 0
    for off in range(start, end, 2):
        if off == field:
            continue
        total = (total + ((image[off] << 8) | image[off + 1])) & 0xFFFF
    return total


def _stamp_sum16(buf: bytearray) -> None:
    field = 0x4000
    cs = _compute_sum16(buf, PROTECTED_PREFIX, len(buf), field)
    buf[field] = (cs >> 8) & 0xFF
    buf[field + 1] = cs & 0xFF


class _CapabilityDrivenFlashProvider(SimulatedFlashProvider):
    """Simulated FlashProvider declaring EEPROM read/write, reboot, and cal-region capabilities."""

    def __init__(
        self,
        initial_rom: bytes | bytearray,
        *,
        initial_eeprom: bytes | bytearray,
        provider_id: str = CAPABLE_PROVIDER_ID,
    ) -> None:
        super().__init__(
            initial_rom,
            provider_id=provider_id,
            display_name="Simulated Capability-Driven Flasher",
            ecu_id="SYN01",
            rom_id="SYN01",
            mcu="SIM-32",
            block_size=0x4000,
            chunk_size=0x4000,
            battery_voltage=12.6,
            write_hardware_qualified=True,
        )
        self.eeprom = bytearray(initial_eeprom)
        self.kernel_active = False

    def capabilities(self) -> FlashCapabilities:
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=True,
            read_only_default=True,
            supported_transports=("simulated",),
            expected_rom_sizes=(len(self._memory),),
            block_size=self.block_size,
            protected_prefix_bytes=PROTECTED_PREFIX,
            cal_region_range=CAL_RANGE,
            supports_eeprom=True,
            eeprom_size=EEP_TOTAL_SIZE,
            eeprom_description="4 KB Serial EEPROM",
            supports_reboot=True,
            protected_region_label="Bootloader",
            notes=(
                "Simulated provider exercising capability-driven FlashDialog "
                "EEPROM & cal-only flows."
            ),
        )

    def verify_image_checksums(self, image: bytes | bytearray) -> ChecksumReport:
        field = PROTECTED_PREFIX
        stored = (image[field] << 8) | image[field + 1]
        calculated = _compute_sum16(image, PROTECTED_PREFIX, len(image), field)
        return ChecksumReport(
            layout_key="sim_sum16",
            domains=(
                ChecksumDomainStatus(
                    key="main_sum16",
                    kind="sum16",
                    field=field,
                    stored=stored,
                    calculated=calculated,
                ),
            ),
        )

    def read_eeprom(
        self,
        connection: Any,
        *,
        on_status: Callable[[int, int, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> bytes:
        del connection
        self.kernel_active = True
        total = len(self.eeprom)
        out = bytearray()
        for off in range(0, total, 256):
            if cancel_check is not None and cancel_check():
                raise FlashAbortedError("EEPROM read cancelled by operator")
            end = min(total, off + 256)
            out.extend(self.eeprom[off:end])
            if on_status is not None:
                on_status(end, total, f"Reading EEPROM 0x{off:04X}..0x{end:04X}")
        return bytes(out)

    def write_eeprom(
        self,
        connection: Any,
        image: bytes,
        *,
        confirmed: bool = False,
        backup_path: Path | None = None,
        only_changed_pages: bool = True,
        auto_reboot: bool = False,
        on_status: Callable[[int, int, str], None] | None = None,
        on_stage: Callable[[str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> FlashResult:
        del connection
        if not confirmed:
            return FlashResult(ok=False, detail="write_eeprom requires confirmed=True")
        if len(image) != len(self.eeprom):
            return FlashResult(
                ok=False,
                detail=f"EEPROM size mismatch: expected {len(self.eeprom)}, got {len(image)}",
            )

        self.kernel_active = True
        if on_stage is not None:
            on_stage("backup")
        if cancel_check is not None and cancel_check():
            raise FlashAbortedError("Aborted during pre-write EEPROM backup")
        if backup_path is not None:
            save_atomic_backup(bytes(self.eeprom), Path(backup_path), overwrite=False)

        if on_stage is not None:
            on_stage("writing")
        pages_written = 0
        total = len(image)
        for off in range(0, total, EEP_PAGE_SIZE):
            if cancel_check is not None and cancel_check():
                raise FlashAbortedError("Aborted during EEPROM write")
            end = min(total, off + EEP_PAGE_SIZE)
            if only_changed_pages and self.eeprom[off:end] == image[off:end]:
                continue
            self.eeprom[off:end] = image[off:end]
            pages_written += 1
            if on_status is not None:
                on_status(end, total, f"Writing page 0x{off:04X}")

        if on_stage is not None:
            on_stage("verifying")
        if bytes(self.eeprom) != bytes(image):
            return FlashResult(ok=False, detail="EEPROM post-write verification mismatch")

        if auto_reboot:
            self.kernel_active = False

        return FlashResult(
            ok=True,
            bytes_transferred=pages_written * EEP_PAGE_SIZE,
            sha256=hashlib.sha256(self.eeprom).hexdigest(),
            detail=f"EEPROM write complete: {pages_written} page(s) written and verified.",
        )

    def reboot_ecu(self, connection: Any) -> FlashResult:
        del connection
        self.kernel_active = False
        return FlashResult(ok=True, detail="ECU rebooted into application mode.")


def test_flash_dialog_eeprom_buttons_confirm_dialog_and_e2e_read_write(tmp_path: Path) -> None:
    _ensure_qapp()
    stock = bytes(_build_synthetic_rom())
    orig_eep = bytes((i * 31 + 7) & 0xFF for i in range(EEP_TOTAL_SIZE))
    clone_eep = bytearray(orig_eep)
    clone_eep[0x01E0:0x0200] = b"\xca\xfe\xba\xbe" * 8

    reg = FlashRegistry()
    basic_sim = SimulatedFlashProvider(stock, provider_id="sim.basic", block_size=0x4000)
    eep_prov = _CapabilityDrivenFlashProvider(stock, initial_eeprom=orig_eep)
    reg.register(basic_sim)
    reg.register(eep_prov)

    dlg = FlashDialog(reg, connection_factory=lambda _prov: object())
    try:
        # Basic simulated provider has supports_eeprom=False -> both buttons hidden.
        dlg.select_provider(basic_sim.provider_id)
        assert dlg.read_eeprom_btn.isHidden() is True
        assert dlg.write_eeprom_btn.isHidden() is True

        # Capability-driven provider exposes Read EEPROM, Write EEPROM, and Reboot ECU.
        dlg.select_provider(CAPABLE_PROVIDER_ID)
        assert dlg.read_eeprom_btn.isHidden() is False
        assert dlg.write_eeprom_btn.isHidden() is False
        assert dlg.read_eeprom_btn.isEnabled() is True
        assert dlg.write_eeprom_btn.isEnabled() is True

        # Confirm dialog blocks invalid sizes and existing backup paths.
        existing = tmp_path / "already_there.bin"
        existing.write_bytes(b"do not overwrite")
        bad_size_dlg = dlg.build_eeprom_write_confirm_dialog(
            b"\x00" * 128,
            label="short.bin",
            default_backup_path=tmp_path / "new_bkp.bin",
        )
        assert isinstance(bad_size_dlg, EepromWriteConfirmDialog)
        assert bad_size_dlg.confirm_btn.isEnabled() is False
        assert "4096" in bad_size_dlg.blockers_label.text()
        bad_size_dlg.close()

        bad_bkp_dlg = dlg.build_eeprom_write_confirm_dialog(
            bytes(clone_eep),
            label="clone.bin",
            default_backup_path=existing,
        )
        assert bad_bkp_dlg.confirm_btn.isEnabled() is False
        assert "already exists" in bad_bkp_dlg.blockers_label.text()
        fresh_bkp = tmp_path / "fresh_bkp.bin"
        bad_bkp_dlg.backup_path_edit.setText(str(fresh_bkp))
        assert bad_bkp_dlg.confirm_btn.isEnabled() is True
        assert bad_bkp_dlg.selected_backup_path() == fresh_bkp
        assert bad_bkp_dlg.selected_only_changed_pages() is True
        # Auto-reboot checkbox must be UNCHECKED by default for safety / multi-step workflows.
        assert bad_bkp_dlg.auto_reboot_checkbox.isChecked() is False
        assert bad_bkp_dlg.selected_auto_reboot() is False
        bad_bkp_dlg.close()

        # End-to-end Read EEPROM via FlashDialog worker
        read_out_path = tmp_path / "read_eep.bin"
        got = dlg.run_read_eeprom(read_out_path)
        assert got == orig_eep
        assert read_out_path.read_bytes() == orig_eep
        assert "EEPROM read complete" in dlg.log_box.toPlainText()

        # End-to-end Write EEPROM via FlashDialog worker (auto_reboot=False keeps kernel active)
        res = dlg.run_write_eeprom(
            bytes(clone_eep),
            backup_path=fresh_bkp,
            only_changed_pages=True,
            confirmed=True,
        )
        assert res.ok is True, res.detail
        assert fresh_bkp.read_bytes() == orig_eep
        assert bytes(eep_prov.eeprom) == bytes(clone_eep)
        assert "1 page(s) written" in dlg.log_box.toPlainText()
        assert eep_prov.kernel_active is True

        # Explicit Reboot ECU button transitions ECU back to application mode.
        assert dlg.reboot_ecu_btn.isHidden() is False
        assert dlg.reboot_ecu_btn.isEnabled() is True
        rb_res = dlg.run_reboot_ecu()
        assert rb_res.ok is True, rb_res.detail
        assert "into application" in rb_res.detail
        assert eep_prov.kernel_active is False

        # Operator abort during pre-write backup stops before writing and transitions to ABORTED.
        orig_write_eep = eep_prov.write_eeprom
        abort_bkp = tmp_path / "aborted_bkp.bin"

        def _abort_on_backup(conn_arg, img_arg, **kw):
            orig_stage = kw.get("on_stage")

            def _wrapped_stage(stage: str) -> None:
                if orig_stage is not None:
                    orig_stage(stage)
                if stage == "backup":
                    dlg.request_abort()

            kw["on_stage"] = _wrapped_stage
            return orig_write_eep(conn_arg, img_arg, **kw)

        eep_prov.write_eeprom = _abort_on_backup  # type: ignore[method-assign]
        try:
            other_eep = bytearray(clone_eep)
            other_eep[0x0000] ^= 0xFF
            abort_res = dlg.run_write_eeprom(
                bytes(other_eep),
                backup_path=abort_bkp,
                only_changed_pages=True,
                confirmed=True,
            )
            assert abort_res.ok is False
            assert bytes(eep_prov.eeprom) == bytes(clone_eep)
            assert "ABORTED" in dlg.state_label.text()
        finally:
            eep_prov.write_eeprom = orig_write_eep  # type: ignore[method-assign]
    finally:
        dlg.cleanup_signals()
        dlg.close()


def test_flash_dialog_post_write_baseline_labels_settings_gs_usb_and_flasher_log(
    tmp_path: Path,
) -> None:
    _ensure_qapp()
    stock_bytes = bytes(_build_synthetic_rom())
    calmod = bytearray(stock_bytes)
    calmod[0x9000] ^= 0x01
    _stamp_sum16(calmod)
    calmod_bytes = bytes(calmod)

    reg = FlashRegistry()
    eep_prov = _CapabilityDrivenFlashProvider(
        stock_bytes,
        initial_eeprom=bytes(EEP_TOTAL_SIZE),
    )
    reg.register(eep_prov)

    flash_log_path = tmp_path / logfile.FLASHER_FILE_NAME
    flog = logfile.configure_flasher(flash_log_path)
    dlg = FlashDialog(
        reg,
        connection_factory=lambda _prov: object(),
        default_transport_provider="gs_usb",
        default_channel="128:5",
        default_channel_label="canable F072 gs_usb (128:5)",
        default_interface="can",
    )
    try:
        dlg.select_provider(CAPABLE_PROVIDER_ID)
        assert "canable F072 gs_usb (128:5)" in dlg.connection_summary_label.text()

        # 1. Read stock ROM -> establishes _ecu_baseline_bytes = stock_bytes.
        read_out = dlg.run_read(tmp_path / "stock_read.bin")
        assert read_out.ok is True
        assert flash_log_path.exists()
        assert "ROM" in flash_log_path.read_text(encoding="utf-8")

        # 2. Load calmod via Browse (reference_image=None) -> provider-fallback checksum badge.
        dlg.set_target_image(
            calmod_bytes,
            rom_definition=None,
            reference_image=None,
            label="calmod.bin",
        )
        assert "OK" in dlg.check_checksum_badge.text()

        # 3. Write calmod in fast cal-only mode -> updates ECU baseline to calmod_bytes.
        wr_out = dlg.run_write(
            confirmed=True,
            mode="block",
            reference_image=dlg._best_reference_for_target(),
        )
        assert wr_out.ok is True, wr_out.error
        assert eep_prov.rom_bytes[PROTECTED_PREFIX:] == calmod_bytes[PROTECTED_PREFIX:]

        # 4. Browse back to stock_bytes -> confirm dialog detects diff against calmod baseline
        # within cal_region_range (0x4000..0x1FFFF) and offers fast cal-only write.
        dlg.set_target_image(
            stock_bytes,
            rom_definition=None,
            reference_image=None,
            label="stock.bin",
        )
        confirm = dlg.build_confirm_dialog("write")
        try:
            assert confirm.mode_combo is not None
            assert confirm.selected_write_choice() == "block_ref"
            assert "Calibrations only (0x4000..0x1FFFF, fast)" in confirm.mode_combo.currentText()
        finally:
            confirm.close()

        # 5. SettingsDialog shows friendly gs_usb label while committing technical channel "128:5".
        class _FakeGsUsbProvider(TransportProvider):
            provider_id = "gs_usb"
            display_name = "gs_usb / candleLight (Native USB)"
            capabilities = TransportCapabilities(can_frames=True, isotp_native=True)

            def live_can_interfaces(self):
                return ("can",)

            def supported_interfaces(self):
                return ("can",)

            def is_available(self):
                return (True, "ok")

            def discover(self):
                return [
                    DiscoveredDevice(
                        provider_id="gs_usb",
                        interface="can",
                        channel="128:5",
                        label="gs_usb: canable F072 gs_usb (128:5)",
                        protocol_hint="can",
                    )
                ]

            def open(self, config: TransportConfig) -> TransportConnection:
                del config
                raise NotImplementedError

        treg = TransportRegistry()
        treg.register(_FakeGsUsbProvider())
        sdlg = SettingsDialog(
            theme="dark",
            channel="128:5",
            channel_label="canable F072 gs_usb (128:5)",
            ack=True,
            demo=False,
            record_trc=False,
            provider_id="gs_usb",
            interface="can",
            transport_registry=treg,
        )
        try:
            assert sdlg.channel_combo.currentText() == "canable F072 gs_usb (128:5)"
            sdlg.scan_adapters()
            assert sdlg.channel_combo.currentText() == "canable F072 gs_usb (128:5)"
            sdlg._on_apply()
            assert sdlg.result_value is not None
            assert sdlg.result_value.channel == "128:5"
            assert sdlg.result_value.channel_label == "canable F072 gs_usb (128:5)"
        finally:
            sdlg.close()
    finally:
        dlg.cleanup_signals()
        dlg.close()
        for handler in tuple(flog.handlers):
            flog.removeHandler(handler)
            handler.close()
        flog.addHandler(logging.NullHandler())


def test_flash_dialog_updates_vbat_and_block_progress_live() -> None:
    """FlashDialog updates ecu_vbat_badge and block progress bar/log from FlashProgress."""
    from nulz.flashing.types import FlashProgress

    _ensure_qapp()
    rom = _build_synthetic_rom()
    prov = _CapabilityDrivenFlashProvider(rom, initial_eeprom=bytes([0xFF] * EEP_TOTAL_SIZE))
    freg = FlashRegistry()
    freg.register(prov)
    dlg = FlashDialog(
        freg,
        connection_factory=lambda _prov: object(),
        default_channel="sim0",
    )
    dlg.select_provider(CAPABLE_PROVIDER_ID)
    try:
        dlg._handle_progress(
            FlashProgress(
                state="writing",
                bytes_done=4096,
                bytes_total=1015296,
                block_index=1,
                block_total=256,
                message="Programming ECU flash (4.0 KB / 991.5 KB)...",
                battery_voltage=11.68,
            )
        )
        assert dlg.ecu_vbat_badge.text() == "VBAT: 11.68 V"
        assert "blk 1/256" in dlg.progress_bar.format()
        assert "[blk 1/256]" in dlg.log_box.toPlainText()

        dlg._handle_progress(
            FlashProgress(
                state="writing",
                bytes_done=524288,
                bytes_total=1015296,
                block_index=128,
                block_total=256,
                message="Programming ECU flash (512.0 KB / 991.5 KB)...",
                battery_voltage=10.85,
            )
        )
        assert dlg.ecu_vbat_badge.text() == "VBAT: 10.85 V"
        assert "#F87171" in dlg.ecu_vbat_badge.styleSheet()
        assert "blk 128/256" in dlg.progress_bar.format()
        assert "[blk 128/256]" in dlg.log_box.toPlainText()
    finally:
        dlg.cleanup_signals()
        dlg.close()


def test_flash_dialog_logs_consistent_sampled_blocks_for_read_compare_verify() -> None:
    """Read ROM, Compare ECU, and Verify ECU all emit clean sampled [blk X/Y] log lines."""
    from nulz.flashing.engine import _format_progress_size
    from nulz.flashing.types import FlashProgress

    _ensure_qapp()
    rom = _build_synthetic_rom()
    prov = _CapabilityDrivenFlashProvider(rom, initial_eeprom=bytes([0xFF] * EEP_TOTAL_SIZE))
    freg = FlashRegistry()
    freg.register(prov)
    dlg = FlashDialog(
        freg,
        connection_factory=lambda _prov: object(),
        default_channel="sim0",
    )
    dlg.select_provider(CAPABLE_PROVIDER_ID)
    try:
        total = 1024 * 1024
        blk_sz = 4096
        blk_total = 256
        states: tuple[tuple[FlashState, str], ...] = (
            ("reading", "Reading ECU ROM"),
            ("verifying", "Reading ECU for compare"),
        )
        for state, label in states:
            dlg.log_box.clear()
            dlg._last_progress_state = None
            dlg._last_progress_block = None
            dlg._last_logged_progress_block = None
            dlg._last_progress_log_line = ""

            dlg._handle_progress(
                FlashProgress(
                    state=state,
                    bytes_done=0,
                    bytes_total=total,
                    block_index=0,
                    block_total=blk_total,
                    message=f"{label} (0 B / 1.0 MB)...",
                    battery_voltage=11.44,
                )
            )
            done = 0
            while done < total:
                done = min(total, done + 496)
                blk_idx = min(blk_total, (done + blk_sz - 1) // blk_sz)
                done_txt = _format_progress_size(done)
                total_txt = _format_progress_size(total)
                dlg._handle_progress(
                    FlashProgress(
                        state=state,
                        bytes_done=done,
                        bytes_total=total,
                        block_index=blk_idx,
                        block_total=blk_total,
                        message=f"{label} ({done_txt} / {total_txt})...",
                        battery_voltage=11.44,
                    )
                )
            # Duplicate terminal event must be deduplicated.
            dlg._handle_progress(
                FlashProgress(
                    state=state,
                    bytes_done=total,
                    bytes_total=total,
                    block_index=blk_total,
                    block_total=blk_total,
                    message=f"{label} (1.0 MB / 1.0 MB)...",
                    battery_voltage=11.44,
                )
            )
            lines = [ln for ln in dlg.log_box.toPlainText().splitlines() if ln.strip()]
            # 1 start + 15 sampled intermediate blocks (16..240) + 1 final (256/256) = 17 lines.
            assert len(lines) == 17, f"{state}: expected 17 lines, got {len(lines)}: {lines}"
            assert "[blk 0/256]" not in lines[0]
            assert "[blk 16/256]" in lines[1]
            assert "60.1 KB / 1.0 MB" in lines[1] or "60.5 KB / 1.0 MB" in lines[1]
            assert "[blk 240/256]" in lines[-2]
            assert "[blk 256/256]" in lines[-1]
            assert lines[-1].count("1.0 MB / 1.0 MB") == 1
            assert sum("[blk 256/256]" in ln for ln in lines) == 1
            assert not any("496 B /" in ln for ln in lines)
            assert not any("61504 B" in ln for ln in lines)
    finally:
        dlg.cleanup_signals()
        dlg.close()


def test_flash_dialog_read_and_eeprom_propose_rich_dot_free_filenames(tmp_path: Path) -> None:
    """Read ROM and Read EEPROM save dialogs propose rich, dot-free default filenames."""
    import re

    from PySide6.QtWidgets import QFileDialog

    from nulz.flashing.types import FlashEcuIdentity
    from nulz.qt_ui.dialogs._flash_dialog_actions import (
        on_read_clicked,
        on_read_eeprom_clicked,
    )

    _ensure_qapp()
    stock = bytes(_build_synthetic_rom())
    reg = FlashRegistry()
    prov = _CapabilityDrivenFlashProvider(stock, initial_eeprom=bytes(EEP_TOTAL_SIZE))
    reg.register(prov)

    captured_paths: list[str] = []

    class _FakeFileDialog(QFileDialog):
        @staticmethod
        def getSaveFileName(  # type: ignore[override]
            _parent=None, _title="", initial="", _flt="", *_args, **_kwargs
        ):
            captured_paths.append(str(initial))
            return ("", "")

    dlg = FlashDialog(
        reg,
        connection_factory=lambda _prov: object(),
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        dlg.select_provider(CAPABLE_PROVIDER_ID)

        # 1. Before Identify ECU: falls back to sanitized provider slug + known size + timestamp.
        on_read_clicked(dlg, file_dialog_cls=_FakeFileDialog)
        on_read_eeprom_clicked(dlg, file_dialog_cls=_FakeFileDialog)
        assert len(captured_paths) == 2
        rom_fallback_name = Path(captured_paths[0]).name
        eep_fallback_name = Path(captured_paths[1]).name
        assert re.fullmatch(r"sim_eeprom_capable_256KB_\d{8}-\d{6}_read\.bin", rom_fallback_name)
        assert re.fullmatch(r"sim_eeprom_capable_4KB_\d{8}-\d{6}_eeprom\.bin", eep_fallback_name)
        assert rom_fallback_name.count(".") == 1
        assert eep_fallback_name.count(".") == 1

        # 2. After Identify ECU: includes id, mcu, dot-free size (1_5MB), cal_id, and timestamp.
        dlg._last_identity = FlashEcuIdentity(
            ecu_id="ECU01",
            rom_id="SYN.01",
            mcu="SIM.32",
            rom_size=1_572_864,
            extra={"cal_id": "CAL.7B"},
        )
        captured_paths.clear()
        on_read_clicked(dlg, file_dialog_cls=_FakeFileDialog)
        on_read_eeprom_clicked(dlg, file_dialog_cls=_FakeFileDialog)
        rom_ident_name = Path(captured_paths[0]).name
        eep_ident_name = Path(captured_paths[1]).name
        assert re.fullmatch(r"SYN_01_SIM_32_1_5MB_CAL_7B_\d{8}-\d{6}_read\.bin", rom_ident_name)
        assert re.fullmatch(r"SYN_01_SIM_32_4KB_CAL_7B_\d{8}-\d{6}_eeprom\.bin", eep_ident_name)
        assert rom_ident_name.count(".") == 1
        assert eep_ident_name.count(".") == 1
    finally:
        dlg.cleanup_signals()
        dlg.close()


def test_flash_dialog_checksum_audit_matches_preflight_fail_closed_for_xml_without_checksums(
    tmp_path: Path,
) -> None:
    """FlashDialog must fail closed (like FlashStateMachine) for XML defs lacking <checksum>."""
    from nulz.qt_ui.dialogs._flash_confirm_dialogs import build_confirm_dialog
    from nulz.rom.checksums import ChecksumRegistry
    from nulz.rom.defs import RomDefinition, RomIdDef

    class _ProviderWithRecalc(_CapabilityDrivenFlashProvider):
        def __init__(self, image: bytes) -> None:
            super().__init__(image, initial_eeprom=bytes(EEP_TOTAL_SIZE))
            self.verify_calls = 0
            self.recalc_calls = 0

        def verify_image_checksums(self, image: bytes | bytearray) -> ChecksumReport:
            self.verify_calls += 1
            return super().verify_image_checksums(image)

        def recalculate_image_checksums(self, image: bytes | bytearray) -> bytes:
            self.recalc_calls += 1
            out = bytearray(image)
            out[PROTECTED_PREFIX] ^= 0xFF
            return bytes(out)

    _ensure_qapp()
    stock = bytes(_build_synthetic_rom())
    xml_def_no_cs = RomDefinition(
        rom_id=RomIdDef(
            xmlid="XML_NO_CHECKSUM",
            internal_id_address=0x100,
            internal_id_string="SYNROM01",
            file_size=len(stock),
        ),
        tables=(),
        checksum_layout=None,
        format_id="romraider-xml",
    )

    reg = FlashRegistry()
    prov = _ProviderWithRecalc(stock)
    reg.register(prov)
    empty_cs_reg = ChecksumRegistry(())

    dlg = FlashDialog(
        reg,
        connection_factory=lambda _prov: object(),
        active_rom_bytes=stock,
        active_rom_label="xml_no_cs.bin",
        active_rom_definition=xml_def_no_cs,
        checksum_registry=empty_cs_reg,
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        dlg.select_provider(CAPABLE_PROVIDER_ID)

        # 1) Provider fallback must NOT run when RomDefinition lacks checksums.
        assert dlg._last_checksum_valid is False
        assert dlg._last_checksum_text == "Checksums: unsupported"
        assert dlg.check_checksum_badge.text() == "Checksums: unsupported"
        assert "RomRaider XML" in dlg.check_checksum_badge.toolTip()
        assert prov.verify_calls == 0
        assert dlg._can_recalculate_checksums() is False
        assert dlg.fix_checksums_btn.isHidden() is True

        # Recalculate must fail closed and leave _target_image untouched.
        ok_rec, _txt, _sha = dlg.recalculate_target_checksums()
        assert ok_rec is False
        assert prov.recalc_calls == 0
        assert dlg._target_image == stock

        # FlashConfirmDialog disables Write ROM and Recover ECU and hides Recalculate.
        for op in ("write", "recovery"):
            cdlg = build_confirm_dialog(dlg, op)
            try:
                assert cdlg.confirm_btn.isEnabled() is False
                assert cdlg.recalc_btn.isHidden() is True
                assert "Recalculate checksums before flashing" not in cdlg.blockers_label.text()
            finally:
                cdlg.deleteLater()

        # 2) Non-bool checksum_verifier return must also fail closed in FlashDialog.
        from typing import cast

        dlg.set_checksum_verifier(cast("Any", lambda _img: "CHECKSUM FAILED!"))
        assert dlg._last_checksum_valid is False
        assert dlg.check_checksum_badge.text() == "Checksums: error"
        cdlg_err = build_confirm_dialog(dlg, "write")
        try:
            assert cdlg_err.confirm_btn.isEnabled() is False
        finally:
            cdlg_err.deleteLater()
    finally:
        dlg.cleanup_signals()
        dlg.close()

    # 3) rom_definition=None with empty provider ChecksumReport(domains=()) must also block
    #    recalculate in both FlashDialog and FlashConfirmDialog (audit.source == "missing").
    class _EmptyReportProvider(_ProviderWithRecalc):
        def verify_image_checksums(self, image: bytes | bytearray) -> ChecksumReport:
            self.verify_calls += 1
            return ChecksumReport(layout_key="empty", domains=())

    reg_empty = FlashRegistry()
    prov_empty = _EmptyReportProvider(stock)
    reg_empty.register(prov_empty)
    dlg_empty = FlashDialog(
        reg_empty,
        connection_factory=lambda _prov: object(),
        active_rom_bytes=stock,
        active_rom_label="no_def.bin",
        active_rom_definition=None,
        checksum_registry=empty_cs_reg,
        get_dir=lambda _k: str(tmp_path),
    )
    try:
        dlg_empty.select_provider(CAPABLE_PROVIDER_ID)
        assert dlg_empty._last_checksum_valid is False
        assert dlg_empty._last_checksum_source == "missing"
        assert dlg_empty.check_checksum_badge.text() == "Checksums: no ROM definition"
        assert dlg_empty._can_recalculate_checksums() is False
        assert dlg_empty.fix_checksums_btn.isHidden() is True
        cdlg_empty = build_confirm_dialog(dlg_empty, "write")
        try:
            assert cdlg_empty.confirm_btn.isEnabled() is False
            assert cdlg_empty.recalc_btn.isHidden() is True
        finally:
            cdlg_empty.deleteLater()
    finally:
        dlg_empty.cleanup_signals()
        dlg_empty.close()
