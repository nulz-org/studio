"""Headless Qt UI tests for Serial EEPROM Read & Write inside FlashDialog."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from tools.can_dashboard.flashing.simulator import SimulatedFlashProvider
from tools.can_dashboard.model import FrameRecord
from tools.can_dashboard.plugins.api import FlashRegistry
from tools.can_dashboard.plugins.flashers import (
    HITACHI_CAN_PROVIDER_ID,
    HitachiCanFlashProvider,
    HitachiCanPluginConfig,
)
from tools.can_dashboard.qt_ui.dialogs.flash_dialog import (
    EepromWriteConfirmDialog,
    FlashDialog,
)
from tools.can_dashboard.transport.base import TransportConfig, TransportConnection
from tools.hitachi_flasher import (
    CanFrame as FlasherCanFrame,
    EEP_TOTAL_SIZE,
    HitachiEcuSimulator,
    HitachiFlasherConfig,
    build_synthetic_rom,
)
from tools.hitachi_flasher.tests.test_eep_kernel_client import _HandoffCanBus


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


class _EepBridgeConnection(TransportConnection):
    def __init__(self, bridge: _HandoffCanBus) -> None:
        super().__init__(TransportConfig(provider_id="sim", channel="sim0", listen_only=False))
        self._bridge = bridge

    def open(self) -> None:
        self._is_open = True

    def close(self) -> None:
        self._is_open = False

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del is_remote_frame, timeout_s
        self._bridge.send(
            FlasherCanFrame(
                arbitration_id=int(can_id),
                data=bytes(data),
                is_extended_id=bool(is_extended_id),
            )
        )

    def recv_frame(self, timeout_s: float = 0.05) -> FrameRecord | None:
        frame = self._bridge.recv(timeout_s)
        if frame is None:
            return None
        return FrameRecord(
            timestamp=frame.timestamp_s,
            arbitration_id=frame.arbitration_id,
            data=frame.data,
            is_extended_id=frame.is_extended_id,
        )


def _fast_hitachi_provider() -> HitachiCanFlashProvider:
    t = [0.0]

    def _clk() -> float:
        t[0] += 0.001
        return t[0]

    return HitachiCanFlashProvider(
        config=HitachiCanPluginConfig(
            mcu="auto",
            hardware_qualified=True,
            flasher=HitachiFlasherConfig(
                erase_poll_interval_s=0.0,
                verify_poll_interval_s=0.0,
                post_reset_delay_s=0.0,
            ),
        ),
        clock=_clk,
        sleep=lambda _s: None,
    )


def test_flash_dialog_eeprom_buttons_confirm_dialog_and_e2e_read_write(tmp_path: Path) -> None:
    _ensure_qapp()
    stock = build_synthetic_rom(rom_size=0x180000, key32=0x04C9BD9F, part_tag=b"11ME3B00000")
    orig_eep = bytes((i * 31 + 7) & 0xFF for i in range(EEP_TOTAL_SIZE))
    clone_eep = bytearray(orig_eep)
    clone_eep[0x01E0:0x0200] = b"\xCA\xFE\xBA\xBE" * 8

    sim = HitachiEcuSimulator(stock, eeprom_bytes=orig_eep, part_number=b"11ME3B00000")
    bridge = _HandoffCanBus(sim)
    conn = _EepBridgeConnection(bridge)
    conn.open()

    reg = FlashRegistry()
    sim_prov = SimulatedFlashProvider(stock)
    hitachi_prov = _fast_hitachi_provider()
    reg.register(sim_prov)
    reg.register(hitachi_prov)

    dlg = FlashDialog(
        reg,
        connection_factory=lambda _prov: conn,
    )
    try:
        # Simulated provider has no EEPROM support -> both buttons hidden.
        dlg.select_provider(sim_prov.provider_id)
        assert dlg.read_eeprom_btn.isHidden() is True
        assert dlg.write_eeprom_btn.isHidden() is True

        # Hitachi CAN provider exposes both Read EEPROM and Write EEPROM.
        dlg.select_provider(HITACHI_CAN_PROVIDER_ID)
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
        bad_bkp_dlg.close()

        # End-to-end Read EEPROM via FlashDialog worker
        read_out_path = tmp_path / "read_eep.bin"
        got = dlg.run_read_eeprom(read_out_path)
        assert got == orig_eep
        assert read_out_path.read_bytes() == orig_eep
        assert "EEPROM read complete" in dlg.log_box.toPlainText()

        # End-to-end Write EEPROM via FlashDialog worker
        res = dlg.run_write_eeprom(
            bytes(clone_eep),
            backup_path=fresh_bkp,
            only_changed_pages=True,
            confirmed=True,
        )
        assert res.ok is True, res.detail
        assert fresh_bkp.read_bytes() == orig_eep
        assert bytes(sim.eeprom) == bytes(clone_eep)
        assert "1 page(s) written" in dlg.log_box.toPlainText()

        # Operator abort during pre-write backup stops before writing and transitions to ABORTED.
        orig_read_all = hitachi_prov.write_eeprom
        abort_bkp = tmp_path / "aborted_bkp.bin"

        def _abort_on_backup(conn_arg, img_arg, **kw):
            orig_stage = kw.get("on_stage")

            def _wrapped_stage(stage: str) -> None:
                if orig_stage is not None:
                    orig_stage(stage)
                if stage == "backup":
                    dlg.request_abort()

            kw["on_stage"] = _wrapped_stage
            return orig_read_all(conn_arg, img_arg, **kw)

        hitachi_prov.write_eeprom = _abort_on_backup  # type: ignore[method-assign]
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
            assert bytes(sim.eeprom) == bytes(clone_eep)
            assert "ABORTED" in dlg.state_label.text()
        finally:
            hitachi_prov.write_eeprom = orig_read_all  # type: ignore[method-assign]
    finally:
        dlg.cleanup_signals()
        dlg.close()
