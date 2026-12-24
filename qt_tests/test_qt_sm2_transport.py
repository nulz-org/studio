"""Headless Qt tests for Scanmatik 2 / 2 Pro (sm2) UI, Settings, Flasher, and DTC integration."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox

from nulz import cli, settings
from nulz.diagnostics import BUILTIN_OBD2_TARGET
from nulz.flashing import FlashCapabilities, FlashEcuIdentity
from nulz.plugins.api import FlashRegistry, FlashResult
from nulz.protocols.base import ProtocolRegistry
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.transport import (
    J2534Transport,
    Sm2Transport,
    TransportConfig,
    TransportConnection,
    TransportRegistry,
)

if TYPE_CHECKING:
    from pathlib import Path


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    return app


@dataclass
class _FakeSm2UsbDev:
    bus: int
    address: int
    idVendor: int = 0x20A2  # noqa: N815
    idProduct: int = 0x0001  # noqa: N815


class _StubSm2Conn(TransportConnection):
    supports_non_intrusive_vbatt: bool = True

    def __init__(self, config: TransportConfig, *, vbatt: float = 12.75) -> None:
        super().__init__(config)
        self._vbatt = vbatt

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def read_battery_voltage(self) -> float:
        return self._vbatt


class _StubSm2FlashProvider:
    provider_id = "stub.sm2.flash"
    display_name = "Stub SM2 Flasher"
    supported_ecus = ("TEST-ECU",)

    def __init__(self, *, force_can_pins: str | None = None) -> None:
        self.opened_configs: list[TransportConfig] = []
        self.force_can_pins = force_can_pins

    def capabilities(self) -> FlashCapabilities:
        return FlashCapabilities(
            supports_read=True,
            supports_verify=False,
            supports_write=False,
            supported_transports=("sm2", "j2534"),
            expected_rom_sizes=(4096,),
            block_size=4096,
        )

    def preferred_transport_config(self, transport_id: str, channel: str) -> TransportConfig:
        opts: dict[str, Any] = {"isotp_tx_id": 0x7E0, "isotp_rx_id": 0x7E8}
        if self.force_can_pins is not None:
            opts["can_pins"] = self.force_can_pins
        return TransportConfig(
            provider_id=transport_id,
            interface="iso15765",
            protocol="iso15765",
            channel=channel,
            bitrate=500_000,
            options=opts,
        )

    def identify_ecu(self, connection: Any) -> FlashEcuIdentity:
        self.opened_configs.append(connection.config)
        vbatt = connection.read_battery_voltage()
        return FlashEcuIdentity(
            ecu_id="SM2-TEST-ECU",
            rom_id="SM2ROM01",
            mcu="TEST",
            rom_size=4096,
            protocol="iso15765",
            battery_voltage=vbatt,
        )

    def read_rom(self, connection: Any, *, on_progress: Any = None) -> bytes:
        self.opened_configs.append(connection.config)
        if callable(on_progress):
            on_progress(4096, 4096)
        return b"\xaa" * 4096

    def verify_rom(self, connection: Any, image: bytes) -> FlashResult:
        del connection, image
        return FlashResult(ok=True, detail="ok")

    def write_rom(
        self,
        connection: Any,
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Any = None,
    ) -> FlashResult:
        del connection, image, confirmed, on_progress
        return FlashResult(ok=False, detail="write not supported in stub")


def test_settings_dialog_sm2_discovery_and_session_only_options(tmp_path: Path) -> None:
    _ensure_qapp()
    sm2_prov = Sm2Transport(discover_fn=lambda: [_FakeSm2UsbDev(bus=20, address=5)])
    reg = TransportRegistry((sm2_prov,))

    dlg = SettingsDialog(
        theme="dark",
        channel="0",
        ack=True,
        demo=False,
        record_trc=False,
        provider_id="sm2",
        interface="can",
        bitrate=500_000,
        transport_options={"can_pins": "6/14", "termination_120_ohm": True, "kline_pins": "7"},
        transport_registry=reg,
    )
    try:
        found = dlg.scan_adapters()
        assert len(found) == 1
        assert dlg.channel_combo.count() == 1
        assert dlg.channel_combo.currentText() == "Scanmatik 2 / 2 Pro (USB 20:5)"

        pins_cb = dlg._provider_option_widgets["can_pins"]
        term_chk = dlg._provider_option_widgets["termination_120_ohm"]
        kline_cb = dlg._provider_option_widgets["kline_pins"]
        assert isinstance(pins_cb, QComboBox)
        assert isinstance(term_chk, QCheckBox)
        assert isinstance(kline_cb, QComboBox)
        assert term_chk.isEnabled() is True
        assert term_chk.isChecked() is True

        # Switching away from 6/14 disables and clears 120-ohm termination.
        idx_3_11 = pins_cb.findData("3/11")
        assert idx_3_11 >= 0
        pins_cb.setCurrentIndex(idx_3_11)
        assert term_chk.isEnabled() is False
        assert term_chk.isChecked() is False

        # Switching back to 6/14 re-enables 120-ohm termination.
        idx_6_14 = pins_cb.findData("6/14")
        pins_cb.setCurrentIndex(idx_6_14)
        assert term_chk.isEnabled() is True
        term_chk.setChecked(True)

        assert dlg.passive_can_check.isHidden() is False
        assert dlg.passive_can_check.isChecked() is False
        dlg.passive_can_check.setChecked(True)

        dlg._on_apply()
        assert dlg.result_value is not None
        res = dlg.result_value
        assert res.provider_id == "sm2"
        assert res.channel == "20:5"
        assert res.channel_label == "Scanmatik 2 / 2 Pro (USB 20:5)"
        assert res.ack is False
        assert res.transport_options == {
            "can_pins": "6/14",
            "termination_120_ohm": True,
            "kline_pins": "7",
        }
    finally:
        dlg.close()

    # Verify DashboardMainWindow registers sm2 in its default plugin_host registry,
    # persists adapter preferences under connection (excluding vprog/demo), and restores them.
    settings_file = tmp_path / "settings.json"
    plan = cli.parse_cli(["--demo", "--settings", str(settings_file)])
    assert isinstance(plan, cli.LaunchDashboard)
    win = DashboardMainWindow(plan)
    try:
        assert isinstance(win.controller.transport_registry.get("sm2"), Sm2Transport)
        win._apply_settings_result(
            res,
            prev_demo=True,
            prev_conn=("python-can", "pcan", "PCAN_USBBUS1", 500_000, False, ()),
        )
        assert win._transport_provider == "sm2"
        assert win._transport_options == res.transport_options
        # When live CAN is idle/demo, controller adapter config syncs immediately for MCP/diag.
        assert win.controller.transport_provider == "sm2"
        assert win.controller.pcan_channel == "20:5"
        assert win.controller.transport_options == res.transport_options
        # Passive CAN menu item mirrors Settings polarity, persists via toggle_ack, hides on K-Line.
        ack_act = win.menu_actions["conn.ack"]
        assert "Passive CAN" in ack_act.text()
        assert ack_act.isVisible() is True
        assert ack_act.isChecked() is True
        win.toggle_ack()
        assert win._ack is True
        assert ack_act.isChecked() is False
        assert win.controller.settings.connection.listen_only is False
        win.toggle_ack()
        assert win._ack is False
        assert ack_act.isChecked() is True
        assert win.controller.settings.connection.listen_only is True
        win._transport_interface = "iso14230"
        win._sync_menu_states(force=True)
        assert ack_act.isVisible() is False
        win._transport_interface = "can"
        win._sync_menu_states(force=True)
        assert ack_act.isVisible() is True
        qt_bridge = QtWorkbenchBridge(win)
        qt_bridge.sync_source_mode(
            provider_id="python-can",
            interface="pcan",
            channel="PCAN_USBBUS1",
            transport_options={},
        )
        assert win._transport_options == {}
        win.controller.wait_background(2.0)
        raw = json.loads(settings_file.read_text(encoding="utf-8"))
        for forbidden in settings.FORBIDDEN_PERSISTED_KEYS:
            assert forbidden not in raw
        conn_doc = raw.get("connection", {})
        assert conn_doc["provider_id"] == "sm2"
        assert conn_doc["channel"] == "20:5"
        assert conn_doc["listen_only"] is True
        assert conn_doc["options"] == {
            "can_pins": "6/14",
            "termination_120_ohm": True,
            "kline_pins": "7",
        }
        assert "vprog" not in conn_doc
        assert "vprog" not in conn_doc["options"]
        assert "demo" not in conn_doc
    finally:
        win.close()

    # Re-launching restores persisted SM2 options and passive CAN (listen_only) preference.
    plan2 = cli.parse_cli(["--demo", "--settings", str(settings_file)])
    assert isinstance(plan2, cli.LaunchDashboard)
    win2 = DashboardMainWindow(plan2)
    try:
        assert win2._transport_provider == "sm2"
        assert win2._channel == "20:5"
        assert win2._ack is False
        assert win2._transport_options == {
            "can_pins": "6/14",
            "termination_120_ohm": True,
            "kline_pins": "7",
        }
        assert win2.controller.transport_provider == "sm2"
        assert win2.controller.pcan_channel == "20:5"
        assert win2.controller.transport_options == win2._transport_options
    finally:
        win2.close()


def test_flash_dialog_sm2_merges_session_options_and_updates_vbat() -> None:
    _ensure_qapp()
    opened_conns: list[_StubSm2Conn] = []

    class _MockSm2Provider(Sm2Transport):
        def open(self, config: TransportConfig) -> Any:
            conn = _StubSm2Conn(config, vbatt=12.88)
            conn.open()
            opened_conns.append(conn)
            return conn

    treg = TransportRegistry((_MockSm2Provider(),))
    freg = FlashRegistry()
    fprov = _StubSm2FlashProvider()
    freg.register(fprov)

    dlg = FlashDialog(
        freg,
        transport_registry=treg,
        default_transport_provider="sm2",
        default_interface="can",
        default_channel="20:5",
        default_channel_label="Scanmatik 2 Pro (20:5)",
        default_bitrate=500_000,
        default_transport_options={"can_pins": "3/11", "termination_120_ohm": False},
    )
    try:
        assert "Scanmatik 2 Pro (20:5)" in dlg.connection_summary_label.text()
        assert dlg.identify_btn.isEnabled() is True

        dlg.start_identify()
        dlg.wait_for_operation(timeout_s=5.0)
        assert len(opened_conns) == 1
        opened_cfg = opened_conns[0].config
        assert opened_cfg.provider_id == "sm2"
        assert opened_cfg.protocol == "iso15765"
        assert opened_cfg.options["can_pins"] == "3/11"
        assert opened_cfg.options["isotp_tx_id"] == 0x7E0
        assert opened_cfg.options["isotp_rx_id"] == 0x7E8
        assert "12.88 V" in dlg.ecu_vbat_badge.text()
    finally:
        dlg.close()

    # If a flasher overrides can_pins to non-6/14, inherited termination_120_ohm is cleared.
    freg_alt = FlashRegistry()
    freg_alt.register(_StubSm2FlashProvider(force_can_pins="3/11"))
    dlg_alt = FlashDialog(
        freg_alt,
        transport_registry=treg,
        default_transport_provider="sm2",
        default_interface="can",
        default_channel="20:5",
        default_bitrate=500_000,
        default_transport_options={"can_pins": "6/14", "termination_120_ohm": True},
    )
    try:
        dlg_alt.start_identify()
        dlg_alt.wait_for_operation(timeout_s=5.0)
        alt_cfg = opened_conns[-1].config
        assert alt_cfg.options["can_pins"] == "3/11"
        assert alt_cfg.options["termination_120_ohm"] is False
    finally:
        dlg_alt.close()


def test_dtc_dialog_supports_sm2_transport_options() -> None:
    _ensure_qapp()
    treg = TransportRegistry((Sm2Transport(discover_fn=list),))
    preg = ProtocolRegistry()
    dlg = DtcManagerDialog(
        object(),
        transport_registry=treg,
        protocol_registry=preg,
        default_transport_provider="sm2",
        default_interface="can",
        default_channel="20:5",
        default_channel_label="Scanmatik 2 Pro (20:5)",
        default_transport_options={"can_pins": "6/14", "termination_120_ohm": True},
    )
    try:
        snap = dlg._adapter_snapshot()
        assert snap.provider_id == "sm2"
        assert snap.transport_options == {"can_pins": "6/14", "termination_120_ohm": True}
        assert dlg._target_compatibility_reason(BUILTIN_OBD2_TARGET) == ""
    finally:
        dlg.close()


def test_settings_dialog_decouples_live_can_and_migrates_legacy_protocols() -> None:
    _ensure_qapp()
    from PySide6.QtWidgets import QLabel

    reg = TransportRegistry((J2534Transport(), Sm2Transport(discover_fn=list)))
    # Opening Settings with legacy j2534/iso14230 + 10400 baud migrates cleanly to live CAN.
    dlg = SettingsDialog(
        theme="dark",
        channel="fake.dll",
        ack=False,
        demo=False,
        record_trc=False,
        provider_id="j2534",
        interface="iso14230",
        bitrate=10_400,
        transport_registry=reg,
    )
    try:
        assert dlg._selected_interface_id() == "can"
        assert dlg.interface_combo.isHidden() is True
        assert dlg.interface_combo.findData("iso15765") < 0
        assert dlg.interface_combo.findData("iso14230") < 0
        assert dlg.interface_combo.findData("iso9141") < 0
        assert dlg.passive_can_check.isHidden() is False
        assert dlg._parse_bitrate() == 500_000
        can_rates = [dlg.bitrate_combo.itemData(i) for i in range(dlg.bitrate_combo.count())]
        assert can_rates == [500_000, 250_000, 125_000, 1_000_000]
        assert not hasattr(dlg, "conn_capability_label")
        conn_texts = " ".join(lbl.text() for lbl in dlg._conn_tab.findChildren(QLabel))
        assert "ECU Flasher" in conn_texts
        assert "Note: this adapter/protocol" not in conn_texts
        assert "Note: K-Line mode" not in conn_texts

        # Switching to SM2 keeps live CAN settings and hides protocol switching.
        idx_sm2 = dlg.provider_combo.findData("sm2")
        assert idx_sm2 >= 0
        dlg.provider_combo.setCurrentIndex(idx_sm2)
        assert dlg._selected_interface_id() == "can"
        assert dlg.interface_combo.isHidden() is True
        assert dlg.channel_combo.currentText() == "Scanmatik 2 / 2 Pro (Auto)"
        assert dlg.passive_can_check.isHidden() is False
        assert dlg._parse_bitrate() == 500_000
        assert [dlg.bitrate_combo.itemData(i) for i in range(dlg.bitrate_combo.count())] == [
            500_000,
            250_000,
            125_000,
            1_000_000,
        ]

        # Entering any K-Line baud rate (4800..57600) is rejected with a clear K-Line message;
        # out-of-range non-K-Line values report range bounds.
        for bad_kline_baud in ("4800", "9600", "10400", "19200", "38400", "57600"):
            dlg.result_value = None
            dlg.bitrate_combo.setCurrentText(bad_kline_baud)
            dlg._on_apply()
            assert dlg.result_value is None
            assert not dlg.error_label.isHidden()
            assert "K-Line baud rate" in dlg.error_label.text()

        dlg.result_value = None
        dlg.bitrate_combo.setCurrentText("15000")
        dlg._on_apply()
        assert dlg.result_value is None
        assert "out of range" in dlg.error_label.text()
    finally:
        dlg.close()

    # Custom valid CAN bitrates (including low-speed 33333 SW-CAN) are preserved;
    # legacy K-Line bauds reset on CAN providers, while explicit serial-kline baud is preserved
    # when applying Settings without switching away from serial-kline.
    dlg_custom_br = SettingsDialog(
        theme="dark",
        channel="0",
        ack=False,
        demo=False,
        record_trc=False,
        provider_id="sm2",
        interface="can",
        bitrate=33_333,
        transport_registry=reg,
    )
    try:
        assert dlg_custom_br._parse_bitrate() == 33_333
        dlg_custom_br._on_apply()
        assert dlg_custom_br.result_value is not None
        assert dlg_custom_br.result_value.bitrate == 33_333
    finally:
        dlg_custom_br.close()

    from nulz.transport import SerialKlineTransport

    reg_sk = TransportRegistry(
        (SerialKlineTransport(port_lister=list), Sm2Transport(discover_fn=list))
    )
    dlg_sk_keep = SettingsDialog(
        theme="dark",
        channel="/dev/ttyUSB0",
        ack=False,
        demo=False,
        record_trc=False,
        provider_id="serial-kline",
        interface="kline",
        bitrate=4_800,
        transport_registry=reg_sk,
    )
    try:
        dlg_sk_keep._on_apply()
        assert dlg_sk_keep.result_value is not None
        assert dlg_sk_keep.result_value.provider_id == "serial-kline"
        assert dlg_sk_keep.result_value.bitrate == 4_800
    finally:
        dlg_sk_keep.close()

    dlg_legacy_kline_br = SettingsDialog(
        theme="dark",
        channel="0",
        ack=False,
        demo=False,
        record_trc=False,
        provider_id="sm2",
        interface="iso14230",
        bitrate=57_600,
        transport_registry=reg,
    )
    try:
        assert dlg_legacy_kline_br._selected_interface_id() == "can"
        assert dlg_legacy_kline_br._parse_bitrate() == 500_000
    finally:
        dlg_legacy_kline_br.close()

    # Opening Settings with legacy sm2/iso15765 + raw bus:addr migrates cleanly to CAN + label.
    dlg_raw = SettingsDialog(
        theme="dark",
        channel="128:1",
        ack=False,
        demo=False,
        record_trc=False,
        provider_id="sm2",
        interface="iso15765",
        bitrate=500_000,
        transport_registry=reg,
    )
    try:
        assert dlg_raw.interface_combo.isHidden() is True
        assert dlg_raw.interface_combo.findData("iso15765") < 0
        assert dlg_raw.channel_combo.currentText() == "Scanmatik 2 / 2 Pro (USB 128:1)"
        dlg_raw._on_apply()
        assert dlg_raw.result_value is not None
        assert dlg_raw.result_value.channel == "128:1"
        assert dlg_raw.result_value.channel_label == "Scanmatik 2 / 2 Pro (USB 128:1)"
        assert dlg_raw.result_value.interface == "can"
    finally:
        dlg_raw.close()

    # Switching provider auto-scans available adapters, omits placeholder "0" on gs_usb/sm2,
    # and does not auto-switch python-can from "pcan" to synthetic "virtual".
    from nulz.transport import DiscoveredDevice, PythonCanTransport, TransportCapabilities
    from nulz.transport.base import TransportProvider

    class _FakeGsUsbAuto(TransportProvider):
        provider_id = "gs_usb"
        display_name = "gs_usb / candleLight (Native USB)"
        kind = "can"
        capabilities = TransportCapabilities(can_frames=True, raw_tx=True, listen_only=True)

        def supported_interfaces(self) -> tuple[str, ...]:
            return ("can",)

        def discover(self) -> list[DiscoveredDevice]:
            return [
                DiscoveredDevice(
                    provider_id="gs_usb",
                    interface="can",
                    channel="128:3",
                    label="gs_usb: canable F072 gs_usb (128:3)",
                    protocol_hint="can",
                )
            ]

        def open(self, config: TransportConfig) -> TransportConnection:
            del config
            raise NotImplementedError

    class _VirtualOnlyPythonCan(PythonCanTransport):
        def is_available(self) -> tuple[bool, str]:
            return True, "injected"

        def discover(self) -> list[DiscoveredDevice]:
            return [
                DiscoveredDevice(
                    provider_id="python-can",
                    interface="virtual",
                    channel="vcan0",
                    label="virtual: vcan0 (loopback)",
                    protocol_hint="can",
                )
            ]

    reg_auto = TransportRegistry(
        (
            _VirtualOnlyPythonCan(),
            _FakeGsUsbAuto(),
            Sm2Transport(discover_fn=lambda: [_FakeSm2UsbDev(bus=20, address=5)]),
        )
    )
    dlg_auto = SettingsDialog(
        theme="dark",
        channel="PCAN_USBBUS1",
        ack=True,
        demo=False,
        record_trc=False,
        provider_id="python-can",
        interface="pcan",
        transport_registry=reg_auto,
    )
    try:
        dlg_auto.provider_combo.setCurrentIndex(dlg_auto.provider_combo.findData("gs_usb"))
        gs_items = [
            dlg_auto.channel_combo.itemText(i) for i in range(dlg_auto.channel_combo.count())
        ]
        assert gs_items == ["canable F072 gs_usb (128:3)"]
        assert dlg_auto.channel_combo.currentText() == "canable F072 gs_usb (128:3)"

        dlg_auto.provider_combo.setCurrentIndex(dlg_auto.provider_combo.findData("sm2"))
        sm2_items = [
            dlg_auto.channel_combo.itemText(i) for i in range(dlg_auto.channel_combo.count())
        ]
        assert sm2_items == ["Scanmatik 2 / 2 Pro (USB 20:5)"]

        dlg_auto.provider_combo.setCurrentIndex(dlg_auto.provider_combo.findData("python-can"))
        assert dlg_auto._selected_interface_id() == "pcan"
        assert dlg_auto.channel_combo.currentText() == ""
        assert [
            dlg_auto.channel_combo.itemText(i) for i in range(dlg_auto.channel_combo.count())
        ] == ["vcan0"]
    finally:
        dlg_auto.close()


def test_flash_dialog_kline_target_resolves_protocol_and_read_baud_from_live_can_adapter() -> None:
    """K-Line targets select iso14230 and Read Baud independently of global CAN settings."""
    _ensure_qapp()
    opened_cfgs: list[TransportConfig] = []

    class _MockSm2Provider(Sm2Transport):
        def open(self, config: TransportConfig) -> Any:
            conn = _StubSm2Conn(config, vbatt=12.65)
            conn.open()
            opened_cfgs.append(config)
            return conn

    class _StubKlineTcmFlashProvider(_StubSm2FlashProvider):
        provider_id = "stub.kline.tcm"
        display_name = "Stub K-Line TCM Flasher"

        def __init__(self) -> None:
            super().__init__()
            self.read_baudrate = 10_400

        def read_baud_options(self) -> tuple[tuple[str, int], ...]:
            return (("10400 bps (Standard)", 10_400), ("57600 bps (High)", 57_600))

        def set_read_baudrate(self, baud: int) -> None:
            self.read_baudrate = int(baud)

        def preferred_transport_config(self, transport_id: str, channel: str) -> TransportConfig:
            return TransportConfig(
                provider_id=transport_id,
                interface="iso14230",
                protocol="iso14230",
                channel=channel,
                bitrate=self.read_baudrate,
            )

    treg = TransportRegistry((_MockSm2Provider(),))
    freg = FlashRegistry((_StubKlineTcmFlashProvider(),))
    dlg = FlashDialog(
        freg,
        transport_registry=treg,
        default_transport_provider="sm2",
        default_interface="can",
        default_channel="20:5",
        default_bitrate=500_000,
    )
    try:
        assert not dlg.kline_baud_combo.isHidden()
        dlg.start_identify()
        dlg.wait_for_operation(timeout_s=5.0)
        assert opened_cfgs[-1].interface == "iso14230"
        assert opened_cfgs[-1].protocol == "iso14230"
        assert opened_cfgs[-1].bitrate == 10_400

        idx_57k = dlg.kline_baud_combo.findData(57_600)
        assert idx_57k >= 0
        dlg.kline_baud_combo.setCurrentIndex(idx_57k)
        assert "57600 bps" in dlg.connection_summary_label.text()
        dlg.start_identify()
        dlg.wait_for_operation(timeout_s=5.0)
        assert opened_cfgs[-1].protocol == "iso14230"
        assert opened_cfgs[-1].bitrate == 57_600
    finally:
        dlg.cleanup_signals()
        dlg.close()


def test_flash_dialog_transfer_rate_live_vbat_and_notifications(tmp_path: object) -> None:
    """Verify phase-based KB/s & ETA, live VBAT badge updates, and sound/push notifications."""
    from pathlib import Path
    from unittest import mock

    from nulz import audio
    from nulz.flashing import (
        FlashCapabilities,
        FlashProgress,
        FlashSessionOutcome,
    )
    from nulz.flashing.simulator import SimulatedFlashProvider
    from nulz.plugins.api import FlashRegistry, FlashResult
    from nulz.qt_ui.dialogs._flash_dialog_eeprom import (
        handle_eeprom_finished,
        handle_eeprom_write_finished,
    )
    from nulz.qt_ui.dialogs._flash_dialog_ops import handle_op_finished
    from nulz.qt_ui.dialogs._flash_dialog_ui import handle_progress
    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
    from nulz.transport import default_transport_registry

    assert "flash_done" in audio.CUE_SPECS
    assert any(k == "flash_done" for k, _ in audio.CUE_LABELS)

    voltages = iter([11.58, 12.42, 13.10])

    class _FakeSm2Conn:
        supports_non_intrusive_vbatt = True

        def read_battery_voltage(self) -> float:
            return next(voltages, 13.10)

    class _FakeEepProvider(SimulatedFlashProvider):
        def __init__(self) -> None:
            super().__init__(
                b"\xaa" * 64,
                provider_id="fake_sm2_flash",
                display_name="Fake SM2 Flash",
                ecu_id="TEST_ECU",
                rom_id="TEST_ROM",
                mcu="TEST_MCU",
                block_size=32,
                chunk_size=32,
                battery_voltage=11.58,
            )
            self.last_battery_voltage = 11.11

        def capabilities(self) -> FlashCapabilities:
            return FlashCapabilities(
                supports_read=True,
                supports_write=False,
                supports_verify=False,
                supports_eeprom=True,
                eeprom_size=64,
            )

        def read_eeprom(self, _conn: object, on_progress: object = None) -> bytes:
            if callable(on_progress):
                on_progress(32, 64)
                on_progress(64, 64)
            return b"\x55" * 64

    events: list[tuple[str, str, str]] = []
    reg = FlashRegistry()
    reg.register(_FakeEepProvider())
    dlg = FlashDialog(
        reg,
        connection_factory=lambda _prov: _FakeSm2Conn(),
        default_transport_provider="sm2",
        default_channel="128:1",
        on_notify=lambda title, body, cue: events.append((title, body, cue)),
    )
    try:
        # 1. Phase-based transfer rate ignores preceding erase duration.
        fake_now = [85.0]

        def _fake_monotonic() -> float:
            return fake_now[0]

        with mock.patch(
            "nulz.qt_ui.dialogs._flash_dialog_ui.time.monotonic", side_effect=_fake_monotonic
        ):
            handle_progress(
                dlg,
                FlashProgress(state="erasing", bytes_done=0, bytes_total=102_400),
            )
            fake_now[0] = 100.0
            handle_progress(
                dlg,
                FlashProgress(
                    state="writing",
                    bytes_done=1024,
                    bytes_total=102_400,
                    block_index=1,
                    block_total=100,
                    battery_voltage=11.58,
                ),
            )
            assert dlg.ecu_vbat_badge.text() == "VBAT: 11.58 V"
            fake_now[0] = 101.0
            handle_progress(
                dlg,
                FlashProgress(
                    state="writing",
                    bytes_done=7168,
                    bytes_total=102_400,
                    block_index=7,
                    block_total=100,
                    battery_voltage=12.42,
                ),
            )
            # 6 KiB in 1.0 s -> 6.0 KB/s (ignores 15s erase); 93 KiB left -> 15.5 s -> 16s
            assert "(6.0 KB/s, ETA 16s)" in dlg.progress_bar.format()
            assert dlg.ecu_vbat_badge.text() == "VBAT: 12.42 V"

            # Switching phase resets the transfer baseline cleanly.
            fake_now[0] = 102.0
            handle_progress(
                dlg,
                FlashProgress(
                    state="verifying",
                    bytes_done=2048,
                    bytes_total=102_400,
                    battery_voltage=13.10,
                ),
            )
            assert "KB/s" not in dlg.progress_bar.format()
            assert dlg.ecu_vbat_badge.text() == "VBAT: 13.10 V"

        # 2. Notifications fire on complete/error and stay quiet on operator abort.
        handle_op_finished(
            dlg,
            1,
            FlashSessionOutcome(ok=True, operation="write", state="complete", detail="Done"),
        )
        handle_op_finished(
            dlg,
            2,
            FlashSessionOutcome(ok=False, operation="write", state="error", error="Bus lost"),
        )
        handle_op_finished(
            dlg,
            3,
            FlashSessionOutcome(ok=False, operation="read", state="aborted", error="Cancelled"),
        )
        handle_eeprom_finished(dlg, 4, b"\x00" * 64, str(Path(str(tmp_path)) / "eep.bin"), "")
        handle_eeprom_write_finished(
            dlg, 5, FlashResult(ok=False, detail="CRC mismatch"), "CRC mismatch"
        )
        assert [c for _, _, c in events] == ["flash_done", "error", "flash_done", "error"]
        assert "ROM Write complete" in events[0][0]
        assert "ROM Write failed" in events[1][0]
        assert "EEPROM Read complete" in events[2][0]
        assert "EEPROM Write failed" in events[3][0]

        # 3. End-to-end live VBAT polling during EEPROM read updates badge via _probe_live_vbat
        #    and does not regress to stale provider.last_battery_voltage (11.11 V) during throttle.
        events.clear()
        eep_out = Path(str(tmp_path)) / "readback.eep"
        data = dlg.run_read_eeprom(eep_out)
        assert data == b"\x55" * 64
        assert eep_out.read_bytes() == b"\x55" * 64
        assert dlg.ecu_vbat_badge.text() == "VBAT: 11.58 V"
        assert [c for _, _, c in events] == ["flash_done"]
    finally:
        dlg.cleanup_signals()
        dlg.close()

    # 4. FlashDialog connection summary formats raw SM2 channels cleanly and avoids "(Auto) (0)".
    class _Sm2SummaryProv(_FakeEepProvider):
        def capabilities(self) -> FlashCapabilities:
            return FlashCapabilities(
                supports_read=True,
                supported_transports=("sm2",),
            )

    sm2_reg = FlashRegistry()
    sm2_reg.register(_Sm2SummaryProv())
    dlg_sm2 = FlashDialog(
        sm2_reg,
        transport_registry=default_transport_registry(),
        default_transport_provider="sm2",
        default_channel="128:1",
    )
    try:
        assert "Scanmatik 2 / 2 Pro (USB 128:1)" in dlg_sm2.connection_summary_label.text()
        assert "(128:1)" not in dlg_sm2.connection_summary_label.text()
        dlg_sm2.sync_connection_settings(
            provider_id="sm2",
            interface="iso15765",
            channel="0",
            channel_label="Scanmatik 2 / 2 Pro (Auto)",
        )
        assert "Scanmatik 2 / 2 Pro (Auto)" in dlg_sm2.connection_summary_label.text()
        assert "(0)" not in dlg_sm2.connection_summary_label.text()
    finally:
        dlg_sm2.cleanup_signals()
        dlg_sm2.close()


def test_live_connect_auto_uses_can_for_sm2_iso15765_and_surfaces_errors() -> None:
    """Live connect maps SM2/J2534 iso15765 -> raw CAN and surfaces start errors via toast/cue."""
    import types
    from unittest import mock

    from nulz.qt_ui._shell_sessions import _ShellSessionsMixin

    started_calls: list[dict[str, object]] = []
    toasts: list[tuple[str, dict[str, object]]] = []
    dismissed: list[str] = []
    opened_sections: list[str] = []
    cues: list[str] = []

    class _FakeCtrl:
        def __init__(self, *, ok: bool, detail: str = "", active: bool = False) -> None:
            self._ok = ok
            self._active = active
            self.source_detail = detail

        def source_is_active(self) -> bool:
            return self._active

        def start_pcan(self, channel: str, **kwargs: object) -> bool:
            started_calls.append({"channel": channel, **kwargs})
            return self._ok

    class _FakeWin(_ShellSessionsMixin):
        def __init__(
            self,
            provider: str,
            interface: str,
            *,
            ok: bool,
            detail: str = "",
            active: bool = False,
        ) -> None:
            self._transport_provider = provider
            self._transport_interface = interface
            self._channel = "128:1"
            self._bitrate = 500_000
            self._ack = True
            self._transport_options: dict[str, object] = {"can_pins": "6/14"}
            self.controller = _FakeCtrl(ok=ok, detail=detail, active=active)
            self.toasts = types.SimpleNamespace(
                push=lambda msg, **kw: toasts.append((msg, kw)),
                dismiss=dismissed.append,
            )

        def open_settings_dialog(self, *, section: str | int | None = None) -> bool:
            opened_sections.append(str(section))
            return True

        def play_cue(self, cue: str) -> None:
            cues.append(cue)

    # 1. SM2 with iso15765 selected automatically opens raw CAN for live telemetry.
    win_sm2: Any = _FakeWin("sm2", "iso15765", ok=True)
    assert win_sm2._start_live_transport() is True
    assert started_calls[-1]["interface"] == "can"
    assert started_calls[-1]["provider_id"] == "sm2"
    assert dismissed == ["connection_error"]
    assert toasts == []
    assert cues == []

    # 2. Failed live connect surfaces a persistent toast with "Settings..." action and error cue.
    win_kline: Any = _FakeWin(
        "sm2",
        "iso14230",
        ok=False,
        detail="Interface 'iso14230' on provider 'sm2' does not support live CAN streaming",
    )
    assert win_kline._start_live_transport() is False
    assert started_calls[-1]["interface"] == "iso14230"
    assert len(toasts) == 1
    msg, kw = toasts[0]
    assert "Connection failed:" in msg
    assert "iso14230" in msg
    assert kw["persistent"] is True
    assert kw["toast_key"] == "connection_error"
    assert kw["action_label"] == "Settings..."
    assert callable(kw["on_action"])
    kw["on_action"]()
    assert opened_sections == ["connection"]
    assert cues == ["error"]

    # 2b. When a live source is already active, rejected start_pcan emits an error notice for
    #     _pump_tick instead of showing a duplicate sync toast with stale source_detail.
    win_active_reject: Any = _FakeWin(
        "sm2", "iso14230", ok=False, detail="connected to old bus", active=True
    )
    assert win_active_reject._start_live_transport() is False
    assert len(toasts) == 1
    assert cues == ["error"]

    # 3. Async SourceStatus("error", ...) emits an error notice; retired source errors are ignored
    #    by the UI toast pump so stopping/switching adapters never leaves a stale error toast.
    from nulz.controller import DashboardController
    from nulz.inbox import Notice
    from nulz.qt_ui._shell_runtime import _ShellRuntimeMixin
    from nulz.sources import SourceStatus

    ctrl = DashboardController()
    try:
        with mock.patch.object(ctrl, "stop_recording"):
            ctrl._pump_source_status(
                SourceStatus("error", "SM2 USB disconnected"), 1.0, lambda: None
            )
        notices = ctrl.drain_notices()
        assert any(
            n.kind == "source" and n.severity == "error" and "SM2 USB disconnected" in n.detail
            for n in notices
        )
    finally:
        ctrl.close(timeout=1.0)

    pump_toasts: list[str] = []
    pump_cues: list[str] = []

    class _FakePumpWin(_ShellRuntimeMixin):
        def __init__(self, batch: tuple[Notice, ...]) -> None:
            self.closed = False
            self.controller = types.SimpleNamespace(
                pump_step=lambda _budget: types.SimpleNamespace(notices=batch, more_work=False)
            )
            self.toasts = types.SimpleNamespace(push=lambda msg, **_kw: pump_toasts.append(msg))

        def _show_connection_error_toast(self, detail: str, *, play_cue: bool = True) -> None:
            pump_toasts.append(f"conn:{detail}:{play_cue}")
            if play_cue:
                pump_cues.append("error")

        def play_cue(self, cue: str) -> None:
            pump_cues.append(cue)

    retired_notice = Notice(
        id=1,
        origin_sequence=1,
        origin=None,
        retired=True,
        kind="source",
        severity="error",
        detail="old worker stopped",
    )
    active_notice = Notice(
        id=2,
        origin_sequence=2,
        origin=None,
        retired=False,
        kind="source",
        severity="error",
        detail="adapter unplugged",
    )
    win_pump: Any = _FakePumpWin((retired_notice, active_notice))
    win_pump._pump_tick()
    assert pump_toasts == ["conn:adapter unplugged:False"]
    assert pump_cues == ["error"]

    # 4. _sync_source_badge only dismisses the connection error toast on a genuine transition
    #    to source_state == "connected" (never while a dying worker is in "error" or steady-state
    #    connected after a rejected transport switch).
    badge_dismissals: list[str] = []

    class _FakeBadgeLabel:
        def __init__(self) -> None:
            self._text = ""
            self._tip = ""

        def setText(self, text: str) -> None:
            self._text = text

        def toolTip(self) -> str:
            return self._tip

        def setToolTip(self, tip: str) -> None:
            self._tip = tip

    class _FakeBadgeWin(_ShellRuntimeMixin):
        def __init__(self) -> None:
            self._theme = types.SimpleNamespace(
                amber="#f59e0b", green="#22c55e", red="#ef4444", text="#e5e7eb"
            )
            self._demo = False
            self._ack = True
            self._last_src_badge_html = ""
            self._last_source_connected_ok = False
            self.source_badge = _FakeBadgeLabel()
            self.controller = types.SimpleNamespace(source_state="error", source_detail="unplugged")

        def _dismiss_connection_error_toast(self) -> None:
            badge_dismissals.append("dismiss")

    bwin: Any = _FakeBadgeWin()
    # Dying worker still alive (connected=True) but source_state=="error": keep error toast.
    bwin._sync_source_badge(connected=True, in_replay=False, loading_replay=None)
    assert badge_dismissals == []
    # Transition to genuinely connected: dismiss stale error toast once.
    bwin.controller.source_state = "connected"
    bwin._sync_source_badge(connected=True, in_replay=False, loading_replay=None)
    assert badge_dismissals == ["dismiss"]
    # Steady-state connected (e.g. after rejected switch): do not dismiss on subsequent ticks.
    bwin._sync_source_badge(connected=True, in_replay=False, loading_replay=None)
    assert badge_dismissals == ["dismiss"]

    # 5. DtcManagerDialog formats SM2 USB channels cleanly even without a cached channel_label.
    from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog

    dtc_ctrl = DashboardController()
    try:
        dtc_dlg = DtcManagerDialog(
            dtc_ctrl,
            transport_registry=dtc_ctrl.transport_registry,
            protocol_registry=dtc_ctrl.protocol_registry,
            default_transport_provider="sm2",
            default_interface="can",
            default_channel="128:1",
            default_bitrate=500_000,
        )
        try:
            assert "Scanmatik 2 / 2 Pro (USB 128:1)" in dtc_dlg.adapter_label.text()
        finally:
            dtc_dlg.close()
    finally:
        dtc_ctrl.close(timeout=1.0)
