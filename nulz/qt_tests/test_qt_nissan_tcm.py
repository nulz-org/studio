"""Headless Qt UI tests for the Nissan TCM plugin inside FlashDialog."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from tools.can_dashboard.plugins.api import FlashRegistry, TransportRegistry
from tools.can_dashboard.plugins.flashers import (
    HITACHI_CAN_PROVIDER_ID,
    HitachiCanFlashProvider,
)
from tools.can_dashboard.plugins.nissan_tcm import (
    NISSAN_TCM_MPC555_PROVIDER_ID,
    NissanTcmMpc555Config,
    NissanTcmMpc555FlashProvider,
)
from tools.can_dashboard.qt_ui.dialogs.flash_dialog import FlashDialog
from tools.can_dashboard.tests.test_nissan_tcm_plugin import (
    BoschMpc555TcmSimulator,
    _FakeJ2534Mpc555Dll,
    build_synthetic_mpc555_rom,
)
from tools.can_dashboard.transport.j2534 import J2534_PROTOCOL_ISO14230, J2534Transport
from tools.can_dashboard.transport.python_can import PythonCanTransport
from tools.can_dashboard.transport.serial_kline import SerialKlineTransport


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


def test_flash_dialog_nissan_tcm_j2534_discovery_channel_memory_and_read(tmp_path: Path) -> None:
    _ensure_qapp()
    stock = build_synthetic_mpc555_rom()
    sim = BoschMpc555TcmSimulator(stock)
    fake_dll = _FakeJ2534Mpc555Dll(sim, vbatt_mv=12_500)

    def _fake_registry():
        return [
            (
                r"SOFTWARE\PassThruSupport.04.04",
                "Scanmatik - SM2 USB",
                {
                    "Name": "Scanmatik - SM2 USB",
                    "Vendor": "Scanmatik",
                    "FunctionLibrary": r"C:\Program Files\Scanmatik\smj2534.dll",
                    "CAN": 1,
                    "ISO14230": 1,
                },
            )
        ]

    j2534_tp = J2534Transport(
        registry_reader=_fake_registry,
        dll_loader=lambda _path: fake_dll,
    )
    tp_reg = TransportRegistry((PythonCanTransport(), j2534_tp, SerialKlineTransport()))

    tcm_prov = NissanTcmMpc555FlashProvider(
        config=NissanTcmMpc555Config(
            rom_size=1024,
            idle_before_init_s=0.0,
            post_baud_delay_s=0.0,
            session_timeout_s=0.0,
            timeout_s=0.2,
        ),
        sleep=lambda _s: None,
    )
    flash_reg = FlashRegistry((HitachiCanFlashProvider(), tcm_prov))

    dlg = FlashDialog(
        flash_reg,
        transport_registry=tp_reg,
        default_transport_provider="python-can",
        default_channel="PCAN_USBBUS1",
    )
    try:
        # Initially Hitachi CAN selected -> PCAN channel active, K-Line baud selector hidden
        assert dlg.channel_edit.text() == "PCAN_USBBUS1"
        assert dlg.kline_baud_combo.isVisibleTo(dlg.settings_dialog) is False

        # Switch to Nissan TCM -> J2534 auto-selected, SM2 Pro DLL auto-filled, write/recover disabled
        assert dlg.select_provider(NISSAN_TCM_MPC555_PROVIDER_ID) is True
        assert str(dlg.transport_combo.currentData()) == "j2534"
        assert dlg.channel_edit.text() == r"C:\Program Files\Scanmatik\smj2534.dll"
        assert dlg.kline_baud_combo.isVisibleTo(dlg.settings_dialog) is True
        assert dlg.read_btn.isEnabled() is True
        assert dlg.write_btn.isEnabled() is False
        assert dlg.recover_btn.isEnabled() is False
        assert dlg.read_eeprom_btn.isVisibleTo(dlg) is False

        # Switch K-Line read baud to 38400 bps via UI combo
        idx_38400 = dlg.kline_baud_combo.findData(38_400)
        assert idx_38400 >= 0
        dlg.kline_baud_combo.setCurrentIndex(idx_38400)
        assert tcm_prov.read_baudrate == 38_400
        assert "38400 bps" in dlg.connection_summary_label.text()
        assert "smj2534.dll" in dlg.connection_summary_label.text()

        # Run Identify ECU -> opens J2534 with ISO 14230 and logs diagnostic summary
        assert dlg.start_identify() is True
        ident = dlg.wait_for_operation(timeout_s=10.0)
        assert ident is not None
        assert fake_dll.connected_protocol == J2534_PROTOCOL_ISO14230
        assert ident.mcu == "MPC555"
        assert "62368" in dlg.ecu_id_badge.text()
        assert "12.50 V" in dlg.ecu_vbat_badge.text()
        assert "boot=readable" in dlg.log_box.toPlainText()

        # Run Read ROM -> saves exact bytes to disk
        out_path = tmp_path / "tcm_dump.bin"
        outcome = dlg.run_read(output_path=out_path)
        assert outcome.ok is True
        assert out_path.read_bytes() == stock[:1024]

        # Switching back to Hitachi CAN hides K-Line baud selector; switching transport back to
        # python-can restores PCAN_USBBUS1 (per-transport channel memory).
        assert dlg.select_provider(HITACHI_CAN_PROVIDER_ID) is True
        assert dlg.kline_baud_combo.isVisibleTo(dlg.settings_dialog) is False
        idx_pcan = dlg.transport_combo.findData("python-can")
        assert idx_pcan >= 0
        dlg.transport_combo.setCurrentIndex(idx_pcan)
        assert dlg.channel_edit.text() == "PCAN_USBBUS1"
        idx_j2534 = dlg.transport_combo.findData("j2534")
        assert idx_j2534 >= 0
        dlg.transport_combo.setCurrentIndex(idx_j2534)
        assert dlg.channel_edit.text() == r"C:\Program Files\Scanmatik\smj2534.dll"
    finally:
        dlg.close()
