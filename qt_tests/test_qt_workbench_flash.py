"""Offscreen PySide6 tests for ECU Flasher dialog, abort, recovery, and safety lockouts."""

from __future__ import annotations

import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from PySide6.QtGui import QCloseEvent

from nulz.flashing import FlashSessionOutcome, SimulatedFlashProvider
from nulz.mcp.bridge import CanTxConfirmationRequest, RomEditConfirmationRequest
from nulz.plugins import FlashRegistry
from nulz.plugins.flashers import UdsFlashProvider
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.checksums import ChecksumDomainStatus, ChecksumReport
from nulz.rom.defs import RomDefinition, RomIdDef
from nulz.rom.engine import RomSession
from nulz.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
    TransportRegistry,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class QtWorkbenchFlashTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_phase4c_flash_dialog_read_verify_compare_write_abort_and_recovery(self) -> None:
        stock_buf = bytearray(bytes(range(256)) * 16)  # 4 KiB
        stock_buf[0x10:0x15] = b"SYN01"
        stock = bytes(stock_buf)
        tuned = bytearray(stock)
        tuned[0x400:0x420] = b"\xab" * 0x20
        tuned_bytes = bytes(tuned)
        rom_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="SYN01",
                internal_id_address=0x10,
                internal_id_string="SYN01",
                file_size=len(stock),
            ),
            checksum_layout=None,
            tables=(),
        )

        def valid_cs(_img: bytes) -> ChecksumReport:
            return ChecksumReport(
                layout_key="sim",
                domains=(ChecksumDomainStatus("main", "sum16", 0, 1, 1),),
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "flash_env" / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()
                # Built-in UdsFlashPlugin + Tools -> ECU Flasher... menu action exist.
                self.assertIn("tools.flasher", win._menu_actions)
                self.assertIsNotNone(win.plugin_host.flash_providers.get("j2534.uds"))

                # 1) open_flash_dialog() works with an active dirty RomSession (uses .working).
                dirty_sess = RomSession(rom_def, stock)
                dirty_sess.working[0x400] ^= 0xFF
                self.assertTrue(dirty_sess.is_dirty)
                fake_rom_plugin = types.SimpleNamespace(session=dirty_sess, pack=None)
                orig_rom_plugin = getattr(win, "rom_plugin", None)
                win.rom_plugin = cast("Any", fake_rom_plugin)
                captured_dlgs: list[FlashDialog] = []

                def _fake_exec(dlg_self: FlashDialog) -> int:
                    captured_dlgs.append(dlg_self)
                    self.assertEqual(dlg_self._target_image, bytes(dirty_sess.working))
                    self.assertIn("unsaved", dlg_self.rom_status_label.text().lower())
                    return 0

                try:
                    with mock.patch.object(FlashDialog, "exec", _fake_exec):
                        win.open_flash_dialog()
                    self.assertEqual(len(captured_dlgs), 1)
                finally:
                    win.rom_plugin = orig_rom_plugin

                # 2) Slow-read simulator to exercise threaded Abort, close-guard, and lockouts.
                read_started = threading.Event()
                allow_next_chunk = threading.Event()

                class _SlowAbortSim(SimulatedFlashProvider):
                    pause_on_first_chunk: bool = False

                    def read_rom(self, connection: Any, *, on_progress: Any = None) -> bytes:
                        del connection
                        total = len(self._memory)
                        out = bytearray()
                        for idx, off in enumerate(range(0, total, self.chunk_size)):
                            end = min(total, off + self.chunk_size)
                            out.extend(self._memory[off:end])
                            if on_progress is not None:
                                on_progress(end, total)
                            if idx == 0 and self.pause_on_first_chunk:
                                read_started.set()
                                allow_next_chunk.wait(timeout=3.0)
                        return bytes(out)

                sim = _SlowAbortSim(
                    stock,
                    provider_id="sim.qt",
                    ecu_id="SYN01",
                    rom_id="SYN01",
                    block_size=0x400,
                    chunk_size=0x200,
                    battery_voltage=12.6,
                    write_hardware_qualified=True,
                )
                sim.pause_on_first_chunk = False
                win.plugin_host.flash_providers.register(sim)

                bus_conflict = {"reason": ""}
                settings_opened: list[bool] = []

                def resolver(data: bytes) -> RomDefinition | None:
                    return rom_def if rom_def.match_image(data) else None

                dlg = FlashDialog(
                    win.plugin_host.flash_providers,
                    checksum_registry=win.plugin_host.checksums,
                    transport_registry=win.plugin_host.transports,
                    default_transport_provider="python-can",
                    default_channel="PCAN_USBBUS1",
                    default_interface="pcan",
                    active_rom_bytes=tuned_bytes,
                    active_rom_definition=rom_def,
                    active_rom_label="SYN01 tuned.bin",
                    rom_definition_resolver=resolver,
                    live_bus_conflict_provider=lambda: bus_conflict["reason"],
                    on_disconnect_live_bus=lambda: bus_conflict.__setitem__("reason", ""),
                    on_open_connection_settings=lambda: settings_opened.append(True),
                    on_flashing_active_changed=win._set_flashing_active,
                    parent=win,
                )
                try:
                    dlg.set_checksum_verifier(valid_cs)
                    self.assertTrue(dlg.select_provider("sim.qt"))
                    self.assertTrue(dlg.current_policy().verify_after_write)
                    # Unified adapter architecture: no separate FlashDialog.settings_dialog.
                    self.assertFalse(dlg.write_btn.autoDefault())
                    self.assertFalse(dlg.close_btn.autoDefault())
                    self.assertFalse(hasattr(dlg, "settings_dialog"))
                    self.assertFalse(hasattr(dlg, "transport_combo"))
                    self.assertFalse(hasattr(dlg, "channel_edit"))
                    dlg.settings_btn.click()
                    self.assertEqual(settings_opened, [True])
                    self.assertIn("4 KB", dlg.check_size_badge.text())
                    self.assertIn("OK", dlg.check_checksum_badge.text())
                    self.assertTrue(dlg.read_eeprom_btn.isHidden())
                    # Built-in UdsFlashPlugin provider selectable cleanly in FlashDialog.
                    self.assertTrue(dlg.select_provider("j2534.uds"))
                    self.assertTrue(dlg.read_eeprom_btn.isHidden())
                    # Restore test ROM + simulator provider.
                    dlg.set_checksum_verifier(valid_cs)
                    dlg.set_target_image(
                        tuned_bytes, rom_definition=rom_def, label="SYN01 tuned.bin"
                    )
                    self.assertTrue(dlg.select_provider("sim.qt"))
                    self.assertTrue(dlg.start_identify())
                    ident_deadline = time.monotonic() + 3.0
                    while dlg.is_operation_active and time.monotonic() < ident_deadline:
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertIn("SYN01", dlg.ecu_id_badge.text())
                    self.assertIn("12.60 V", dlg.ecu_vbat_badge.text())
                    self.assertTrue(dlg.ecu_boot_badge.isHidden())
                    dlg.clear_log_btn.click()
                    self.assertEqual(dlg.log_box.toPlainText(), "")

                    # 3) Cancel in Read ROM QFileDialog must NOT start a dump.
                    with mock.patch(
                        "nulz.qt_ui.dialogs.flash_dialog.QFileDialog.getSaveFileName",
                        return_value=("", ""),
                    ):
                        dlg._on_read_clicked()
                        self.app.processEvents()
                    self.assertIsNone(dlg.last_read_bytes)

                    # 4) Live bus conflict blocks real-bus provider and Disconnect clears it.
                    bus_conflict["reason"] = "active live CAN connection"
                    self.assertTrue(dlg.select_provider("j2534.uds"))
                    self.assertFalse(dlg.read_btn.isEnabled())
                    self.assertFalse(dlg.run_read().ok)
                    dlg.disconnect_bus_btn.click()
                    self.assertEqual(bus_conflict["reason"], "")
                    self.assertTrue(dlg.read_btn.isEnabled())
                    self.assertTrue(dlg.select_provider("sim.qt"))

                    # 5) Read, Compare (populates baseline + regions in log), Verify.
                    read_out = dlg.run_read(output_path=root / "qt_dump.bin")
                    self.assertTrue(read_out.ok, read_out.error)
                    self.assertEqual((root / "qt_dump.bin").read_bytes(), stock)

                    dlg._reference_image = None
                    cmp_out = dlg.run_compare()
                    self.assertTrue(cmp_out.ok)
                    assert cmp_out.compare_report is not None
                    self.assertEqual(cmp_out.compare_report.differing_blocks, (1,))
                    self.assertEqual(dlg._reference_image, stock)
                    self.assertIn("0x000400..0x000420", dlg.log_box.toPlainText())

                    ver_mismatch = dlg.run_verify()
                    self.assertFalse(ver_mismatch.ok)

                    # 6) Explicit confirmation dialog: ready for valid, blocked on errors.
                    ok_cdlg = dlg.build_confirm_dialog("write")
                    self.assertTrue(ok_cdlg.confirm_btn.isEnabled())
                    ok_cdlg.deleteLater()

                    def bad_cs(_img: bytes) -> ChecksumReport:
                        return ChecksumReport(
                            layout_key="sim",
                            domains=(ChecksumDomainStatus("main", "sum16", 0, 1, 2),),
                        )

                    dlg.set_checksum_verifier(bad_cs)
                    bad_cdlg = dlg.build_confirm_dialog("write")
                    self.assertFalse(bad_cdlg.confirm_btn.isEnabled())
                    bad_cdlg.deleteLater()
                    dlg.set_checksum_verifier(valid_cs)

                    # Dry-run write succeeds without modifying ECU.
                    dry_out = dlg.run_write(policy=dlg.current_policy(dry_run=True))
                    self.assertTrue(dry_out.ok, dry_out.error)
                    self.assertTrue(dry_out.dry_run)
                    self.assertIn("[DRY-RUN] Simulating write block 1", dlg.log_box.toPlainText())
                    self.assertEqual(sim.rom_bytes, stock)

                    # 7) Unconfirmed write is rejected fail-closed.
                    blocked = dlg.run_write(confirmed=False)
                    self.assertFalse(blocked.ok)

                    # 8) Real threaded Abort via abort_btn.click() + close guards + safety state.
                    sim.pause_on_first_chunk = True
                    read_started.clear()
                    allow_next_chunk.clear()
                    self.assertTrue(dlg.start_write(confirmed=True, mode="block"))
                    self.assertTrue(read_started.wait(timeout=3.0))
                    # Pump queued state_changed signal onto GUI thread.
                    for _ in range(10):
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertTrue(win._flashing_active)
                    self.assertTrue(win.install_safety_state().flashing)
                    self.assertFalse(win.confirm_close_for_update())
                    self.assertFalse(win._menu_actions["tools.flasher"].isEnabled())
                    self.assertFalse(win._menu_actions["conn.demo"].isEnabled())
                    self.assertFalse(win._menu_actions["conn.connect"].isEnabled())
                    self.assertFalse(win._menu_actions["app.check_updates"].isEnabled())
                    self.assertFalse(win._menu_actions["tools.protocol"].isEnabled())
                    self.assertFalse(dlg.settings_btn.isEnabled())
                    # reject / accept / done / close must all refuse while flashing is active.
                    dlg.reject()
                    dlg.accept()
                    dlg.done(0)
                    self.assertTrue(dlg.is_operation_active)
                    # Click real Abort button on GUI thread and release worker.
                    self.assertTrue(dlg.abort_btn.isEnabled())
                    dlg.abort_btn.click()
                    allow_next_chunk.set()
                    abort_out = dlg.wait_for_operation(timeout_s=5.0)
                    sim.pause_on_first_chunk = False
                    assert isinstance(abort_out, FlashSessionOutcome)
                    self.assertFalse(abort_out.ok)
                    self.assertEqual(abort_out.state, "aborted")
                    self.assertFalse(win._flashing_active)
                    self.assertTrue(win._menu_actions["tools.flasher"].isEnabled())
                    self.assertEqual(sim.rom_bytes, stock)

                    # 9) Real block write + Verify PASS.
                    ok_write = dlg.run_write(confirmed=True, mode="block")
                    self.assertTrue(ok_write.ok, ok_write.error)
                    self.assertEqual(sim.rom_bytes, tuned_bytes)
                    self.assertTrue(dlg.run_verify().ok)

                    # 10) Stale RomDefinition is cleared & size mismatch blocks confirm dialog.
                    dlg.set_target_image(b"\x00" * 64, rom_definition=None, label="unknown.bin")
                    self.assertIsNone(dlg._rom_definition)
                    size_cdlg = dlg.build_confirm_dialog("write")
                    self.assertFalse(size_cdlg.confirm_btn.isEnabled())
                    size_cdlg.deleteLater()
                    # Restore matched tuned2 image for fault + recovery test.
                    sim.fail_write_after_blocks = 0
                    tuned2 = bytearray(tuned_bytes)
                    tuned2[0x800] ^= 0xFF
                    dlg.set_target_image(bytes(tuned2), rom_definition=None, label="tuned2.bin")
                    self.assertIs(dlg._rom_definition, rom_def)
                    fault_out = dlg.run_write(confirmed=True, mode="block")
                    self.assertFalse(fault_out.ok)
                    self.assertTrue(fault_out.ecu_corrupted_possible)
                    self.assertTrue(sim.corrupted)

                    # Recovery restores exact stock image.
                    sim.fail_write_after_blocks = None
                    rec_out = dlg.run_recovery(backup_image=stock, confirmed=True)
                    self.assertTrue(rec_out.ok, rec_out.error)
                    self.assertFalse(sim.corrupted)
                    self.assertEqual(sim.rom_bytes, stock)
                    self.assertFalse(win._flashing_active)
                    self.assertFalse(win.install_safety_state().flashing)

                    # 11) Round-2 UI safety checks:
                    # (a) Recovery without any image fails closed.
                    dlg._target_image = b""
                    self.assertFalse(dlg.run_recovery(confirmed=True).ok)
                    # (b) Blocked run_read returns ok=False (never stale _pending_result).
                    bus_conflict["reason"] = "active recording"
                    self.assertTrue(dlg.select_provider("j2534.uds"))
                    blocked_read = dlg.run_read()
                    self.assertFalse(blocked_read.ok)
                    self.assertEqual(blocked_read.operation, "read")
                    bus_conflict["reason"] = ""
                    # (c) Throwing rom_definition_resolver never traps _operation_active.
                    self.assertTrue(dlg.select_provider("sim.qt"))
                    dlg.set_target_image(tuned_bytes, rom_definition=rom_def, label="tuned.bin")
                    dlg._rom_definition_resolver = lambda _b: (_ for _ in ()).throw(
                        RuntimeError("boom")
                    )
                    ok_after_err = dlg.run_write(confirmed=True, mode="block")
                    self.assertTrue(ok_after_err.ok, ok_after_err.error)
                    self.assertFalse(dlg.is_operation_active)
                    self.assertFalse(win._flashing_active)
                finally:
                    dlg.cleanup_signals()
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_ecu_flasher_round3_lockouts_bus_and_transport_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(make_plan(Path(tmp) / "flash_r3" / "settings.json"))
            try:
                # 1) Retiring live worker keeps install_safety_state().live_connected=True and
                #    real _disconnect_live_bus_for_flashing() joins it cleanly.
                release_worker = threading.Event()
                fake_worker = threading.Thread(
                    target=lambda: release_worker.wait(5.0),
                    name="can-live-test",
                    daemon=True,
                )
                fake_worker.start()
                win.controller.worker = fake_worker
                win.controller.stop_source()
                self.assertTrue(win.install_safety_state().live_connected)
                self.assertIn("live CAN", win._flash_bus_conflict_reason())
                release_worker.set()
                win._disconnect_live_bus_for_flashing()
                self.assertFalse(win.install_safety_state().live_connected)
                self.assertEqual(win._flash_bus_conflict_reason(), "")

                # 2) _set_flashing_active(True) locks top-bar buttons, menus, closeEvent, bridge.
                bridge = QtWorkbenchBridge(win)
                win.agent_plugin = cast("Any", type("_StubAgent", (), {"bridge": bridge})())
                bridge.can_tx_gate()._session_tx_ids.add(0x7E0)
                win._last_recording_path = Path(tmp) / "last.mlg"
                win._last_recording_path.write_bytes(b"MLVLG")
                assert win.connect_btn is not None
                assert win.replay_btn is not None
                assert win.settings_btn is not None
                win._set_flashing_active(True)
                try:
                    self.assertTrue(bridge.is_flashing_active())
                    self.assertEqual(bridge.can_tx_gate().granted_tx_ids(), ())
                    dec = bridge.confirm_can_tx(
                        CanTxConfirmationRequest(
                            kind="control_connection",
                            action="connect_ack",
                            rationale="test",
                            interface="python-can:pcan:PCAN_USBBUS1",
                            bitrate=500_000,
                            ack_mode=True,
                        )
                    )
                    self.assertEqual(dec.decision, "deny")
                    self.assertFalse(
                        bridge.confirm_rom_edit(
                            RomEditConfirmationRequest(
                                op="set_cells",
                                table_id="tbl",
                                table_name="Fuel",
                                changed_cells=1,
                                rationale="test",
                            )
                        )
                    )
                    self.assertFalse(win.connect_btn.isEnabled())
                    self.assertFalse(win.replay_btn.isEnabled())
                    self.assertFalse(win.settings_btn.isEnabled())
                    self.assertFalse(win._menu_actions["file.last_recording"].isEnabled())
                    self.assertFalse(win._menu_actions["rec.trc"].isEnabled())
                    if "ch.dynpage" in win._menu_actions:
                        self.assertFalse(win._menu_actions["ch.dynpage"].isEnabled())
                    ev = QCloseEvent()
                    win.closeEvent(ev)
                    self.assertFalse(ev.isAccepted())
                finally:
                    win._set_flashing_active(False)
                    bridge.close()
                # connect_btn re-enables immediately upon _set_flashing_active(False).
                self.assertTrue(win.connect_btn.isEnabled())

                # 3) Single-instance guard recovers from stale deleted dialog (RuntimeError).
                class _DeletedDialog:
                    def raise_(self) -> None:
                        raise RuntimeError("Internal C++ object already deleted")

                win._active_flash_dialog = cast("Any", _DeletedDialog())
                win._flashing_active = True  # block exec() right after recovery check
                win.open_flash_dialog()
                self.assertIsNone(win._active_flash_dialog)
                win._flashing_active = False

                # 4) FlashDialog transport config, fail-closed probe, PONR abort, cleanup.
                opened_cfgs: list[TransportConfig] = []

                class _CaptureTransport(TransportProvider):
                    capabilities = TransportCapabilities(raw_tx=True)

                    def __init__(self, pid: str) -> None:
                        self.provider_id = pid
                        self.display_name = pid

                    def discover(self) -> list[DiscoveredDevice]:
                        return []

                    def open(self, config: TransportConfig) -> TransportConnection:
                        opened_cfgs.append(config)
                        return cast("TransportConnection", object())

                treg = TransportRegistry()
                treg.register(_CaptureTransport("python-can"))
                treg.register(_CaptureTransport("j2534"))
                freg = FlashRegistry()
                freg.register(UdsFlashProvider())

                dlg = FlashDialog(
                    freg,
                    transport_registry=treg,
                    default_transport_provider="python-can",
                    default_channel="PCAN_USBBUS1",
                    default_interface="pcan",
                    default_bitrate=10_400,  # K-Line default must NOT leak into CAN transports
                    default_reset_channel=True,
                    live_bus_conflict_provider=lambda: (_ for _ in ()).throw(
                        RuntimeError("probe boom")
                    ),
                    parent=win,
                )
                try:
                    # Throwing conflict probe fails closed!
                    self.assertIn("unable to verify", dlg._bus_conflict_reason())
                    self.assertFalse(dlg.read_btn.isEnabled())

                    # Clearing channel via sync_connection_settings must NOT fall back.
                    dlg.sync_connection_settings(
                        provider_id="python-can",
                        interface="pcan",
                        channel="",
                    )
                    self.assertEqual(dlg._snapshot_transport_selection()[1], "")
                    self.assertFalse(dlg.read_btn.isEnabled())
                    self.assertIn("Connection Settings", dlg.connection_summary_label.text())

                    # Switching synced adapter to an unsupported transport disables actions.
                    dlg.sync_connection_settings(
                        provider_id="serial-kline",
                        interface="kline",
                        channel="COM4",
                    )
                    self.assertFalse(dlg.read_btn.isEnabled())
                    self.assertIn("not supported", dlg.connection_summary_label.text())

                    # Restoring compatible J2534 adapter updates summary with friendly label.
                    dlg.sync_connection_settings(
                        provider_id="j2534",
                        interface="can",
                        channel=r"C:\Program Files (x86)\Scanmatik\smj2534.dll",
                        channel_label="SM2 USB (Scanmatik) [32-bit]",
                    )
                    self.assertIn(
                        "SM2 USB (Scanmatik) [32-bit]", dlg.connection_summary_label.text()
                    )

                    # CAN bitrate guard (10400/57600 -> 500000, 33333 preserved), socketcan
                    # inference, reset_channel.
                    prov = dlg.selected_provider()
                    assert prov is not None
                    dlg._open_connection(prov, transport_id="python-can", channel="can0")
                    self.assertEqual(opened_cfgs[-1].interface, "socketcan")
                    self.assertEqual(opened_cfgs[-1].bitrate, 500_000)
                    self.assertTrue(opened_cfgs[-1].reset_channel)

                    dlg.sync_connection_settings(
                        provider_id="j2534", interface="can", channel="Tactrix", bitrate=57_600
                    )
                    dlg._open_connection(prov, transport_id="j2534", channel="Tactrix")
                    self.assertEqual(opened_cfgs[-1].interface, "can")
                    self.assertEqual(opened_cfgs[-1].bitrate, 500_000)

                    dlg.sync_connection_settings(
                        provider_id="j2534", interface="can", channel="Tactrix", bitrate=33_333
                    )
                    dlg._open_connection(prov, transport_id="j2534", channel="Tactrix")
                    self.assertEqual(opened_cfgs[-1].bitrate, 33_333)

                    with self.assertRaises(RuntimeError):
                        dlg._open_connection(prov, transport_id="nonexistent", channel="can0")

                    # request_abort checks live machine PONR even when _current_state lags!
                    dlg._current_state = "reading"
                    dlg._machine._state = "erasing"
                    dlg.request_abort()
                    self.assertFalse(dlg._machine._cancel_event.is_set())
                    dlg._machine._state = "idle"
                finally:
                    dlg.cleanup_signals()
                    dlg.deleteLater()

                # 5) Emergency cleanup_signals() while worker runs defers unlock cleanly.
                unblock = threading.Event()
                freg2 = FlashRegistry()
                freg2.register(SimulatedFlashProvider(b"\xaa" * 0x400, block_size=0x200))
                dlg2 = FlashDialog(
                    freg2,
                    on_flashing_active_changed=win._set_flashing_active,
                    parent=win,
                )
                try:
                    dlg2._begin_worker(
                        operation="read",
                        target_fn=lambda: (unblock.wait(5.0), None)[1],
                    )
                    self.assertTrue(win._flashing_active)
                    dlg2.cleanup_signals()
                    self.assertTrue(dlg2.has_deferred_worker_cleanup)
                    unblock.set()
                    deadline = time.monotonic() + 3.0
                    while getattr(win, "_flashing_active", False) and time.monotonic() < deadline:
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertFalse(win._flashing_active)
                finally:
                    unblock.set()
                    dlg2.cleanup_signals()
                    dlg2.deleteLater()

                # 6) Read/Verify/Compare update ECU badge via non-intrusive provider identity,
                #    switching provider/adapter resets stale identity, preflight failure resets
                #    stale identity, and live VBAT < 11.0 V is never rolled back on completion.
                from nulz.flashing import (
                    FlashPreflightReport,
                    FlashProgress,
                    FlashSessionOutcome,
                )
                from nulz.qt_ui.dialogs._flash_dialog_ops import _apply_preflight_outcome

                rom_img = b"\x5a" * 0x1000
                for op_name in ("read", "verify", "compare"):
                    freg_id = FlashRegistry()
                    freg_id.register(
                        SimulatedFlashProvider(
                            rom_img,
                            ecu_id="ECU77",
                            rom_id="SYN01",
                            block_size=0x0800,
                            chunk_size=0x0800,
                            battery_voltage=12.6,
                        )
                    )
                    dlg_id = FlashDialog(
                        freg_id,
                        active_rom_bytes=rom_img,
                        active_rom_label="target.bin",
                        parent=win,
                    )
                    try:
                        self.assertEqual(dlg_id.ecu_id_badge.text(), "ECU: Not probed")
                        if op_name == "read":
                            out_id = dlg_id.run_read()
                        elif op_name == "verify":
                            out_id = dlg_id.run_verify()
                        else:
                            out_id = dlg_id.run_compare()
                        self.assertTrue(out_id.ok, out_id.error)
                        self.assertIn("SYN01", dlg_id.ecu_id_badge.text())
                        self.assertIn("12.60 V", dlg_id.ecu_vbat_badge.text())
                    finally:
                        dlg_id.cleanup_signals()
                        dlg_id.deleteLater()

                class _NoCachedIdentitySim(SimulatedFlashProvider):
                    def read_rom(
                        self,
                        connection: object,
                        *,
                        on_progress: object = None,
                    ) -> bytes:
                        data = super().read_rom(connection, on_progress=cast("Any", on_progress))
                        self.last_ecu_identity = None
                        return data

                freg_keep = FlashRegistry()
                freg_keep.register(
                    _NoCachedIdentitySim(
                        rom_img,
                        provider_id="sim.one",
                        ecu_id="ECU77",
                        rom_id="SYN01",
                        block_size=0x0800,
                        chunk_size=0x0800,
                        battery_voltage=12.5,
                    )
                )
                freg_keep.register(
                    SimulatedFlashProvider(
                        rom_img,
                        provider_id="sim.two",
                        ecu_id="ECU88",
                        rom_id="SYN02",
                        block_size=0x0800,
                        chunk_size=0x0800,
                        battery_voltage=12.4,
                    )
                )
                dlg_keep = FlashDialog(freg_keep, parent=win)
                try:
                    self.assertTrue(dlg_keep.select_provider("sim.one"))
                    self.assertTrue(dlg_keep.start_identify())
                    self.assertIsNotNone(dlg_keep.wait_for_operation())
                    self.assertIn("SYN01", dlg_keep.ecu_id_badge.text())
                    # Same provider read without cached identity preserves identified ECU badge.
                    self.assertTrue(dlg_keep.run_read().ok)
                    self.assertIn("SYN01", dlg_keep.ecu_id_badge.text())

                    # Fresh live VBAT (< 11.0 V red warning) is NOT rolled back by stale preflight.
                    dlg_keep._op_live_vbat = None
                    dlg_keep._handle_progress(FlashProgress(state="writing", battery_voltage=10.75))
                    self.assertIn("10.75 V", dlg_keep.ecu_vbat_badge.text())
                    self.assertIn("#F87171", dlg_keep.ecu_vbat_badge.styleSheet())
                    _apply_preflight_outcome(
                        dlg_keep,
                        FlashSessionOutcome(
                            ok=True,
                            operation="write",
                            state="complete",
                            preflight=FlashPreflightReport(
                                passed=True,
                                operation="write",
                                checks=(),
                                ecu_identity=dlg_keep._last_identity,
                                battery_voltage=12.5,
                            ),
                        ),
                    )
                    self.assertIn("10.75 V", dlg_keep.ecu_vbat_badge.text())
                    self.assertIn("#F87171", dlg_keep.ecu_vbat_badge.styleSheet())

                    # Failed preflight with empty identity AND empty VBAT clears both stale badges.
                    dlg_keep._op_live_vbat = None
                    _apply_preflight_outcome(
                        dlg_keep,
                        FlashSessionOutcome(
                            ok=False,
                            operation="write",
                            state="error",
                            preflight=FlashPreflightReport(
                                passed=False,
                                operation="write",
                                checks=(),
                                ecu_identity=None,
                                battery_voltage=None,
                            ),
                        ),
                    )
                    self.assertIsNone(dlg_keep._last_identity)
                    self.assertIsNone(dlg_keep._last_voltage)
                    self.assertEqual(dlg_keep.ecu_id_badge.text(), "ECU: Not probed")
                    self.assertEqual(dlg_keep.ecu_vbat_badge.text(), "VBAT: --")

                    # Switching provider clears identity, VBAT, and ECU-derived ROM baselines.
                    self.assertTrue(dlg_keep.run_read().ok)
                    self.assertIsNotNone(dlg_keep._ecu_baseline_bytes)
                    self.assertIsNotNone(dlg_keep._last_read_bytes)
                    self.assertIs(dlg_keep._reference_image, dlg_keep._ecu_baseline_bytes)
                    self.assertTrue(dlg_keep.select_provider("sim.two"))
                    self.assertIsNone(dlg_keep._last_identity)
                    self.assertIsNone(dlg_keep._last_voltage)
                    self.assertIsNone(dlg_keep._ecu_baseline_bytes)
                    self.assertIsNone(dlg_keep._last_read_bytes)
                    self.assertIsNone(dlg_keep._last_read_path)
                    self.assertIsNone(dlg_keep._reference_image)
                    self.assertEqual(dlg_keep.ecu_id_badge.text(), "ECU: Not probed")

                    # Changing channel or transport_options clears ECU state even if badges empty,
                    # while preserving an independent local editor _reference_image.
                    self.assertTrue(dlg_keep.run_read().ok)
                    self.assertIn("SYN02", dlg_keep.ecu_id_badge.text())
                    dlg_keep.sync_connection_settings(
                        provider_id="gs_usb",
                        interface="can",
                        channel="128:9",
                        transport_options={"bus": 1, "address": 3},
                    )
                    self.assertIsNone(dlg_keep._last_identity)
                    self.assertIsNone(dlg_keep._ecu_baseline_bytes)
                    self.assertIsNone(dlg_keep._last_read_bytes)
                    self.assertIsNone(dlg_keep._reference_image)

                    local_ref_buf = bytearray(rom_img)
                    local_ref_buf[0] ^= 0xFF
                    local_ref = bytes(local_ref_buf)
                    ecu_read = bytes(rom_img)
                    dlg_keep._reference_image = local_ref
                    dlg_keep._ecu_baseline_bytes = ecu_read
                    dlg_keep._last_read_bytes = ecu_read
                    dlg_keep._last_read_path = Path("ecu_read.bin")
                    dlg_keep.sync_connection_settings(
                        provider_id="gs_usb",
                        interface="can",
                        channel="128:9",
                        transport_options={"bus": 1, "address": 4},
                    )
                    self.assertIsNone(dlg_keep._ecu_baseline_bytes)
                    self.assertIsNone(dlg_keep._last_read_bytes)
                    self.assertIsNone(dlg_keep._last_read_path)
                    self.assertIs(dlg_keep._reference_image, local_ref)
                finally:
                    dlg_keep.cleanup_signals()
                    dlg_keep.deleteLater()

                # 7) Switching Target clears cached ECU identity, bootloader/VBAT header badges,
                #    supersession opt-in, and stale ROM ID / size mismatch indicators.
                from nulz.flashing import FlashEcuIdentity
                from nulz.rom import RomDefinition, RomIdDef, RomSupersession

                rom_small = b"\x33" * 0x0800
                rom_small_def = RomDefinition(
                    rom_id=RomIdDef(
                        xmlid="TARGET_B_ROM",
                        ecu_id="TARGET_B_ROM",
                        internal_id_address=0,
                        internal_id_string="TARGET_B_ROM",
                        file_size=len(rom_small),
                    ),
                    checksum_layout=None,
                    tables=(),
                )
                sup_entry = RomSupersession(
                    source="TARGET_A_ROM",
                    target="TARGET_B_ROM",
                    kind="factory-update",
                    mcu="MCU-SIM",
                    flash_size=len(rom_small),
                )

                class _CustomIdSim(SimulatedFlashProvider):
                    def __init__(
                        self,
                        initial: bytes,
                        *,
                        provider_id: str,
                        rom_id: str,
                        in_bootloader: bool = False,
                    ) -> None:
                        super().__init__(
                            initial,
                            provider_id=provider_id,
                            display_name=provider_id,
                            ecu_id=rom_id,
                            rom_id=rom_id,
                            block_size=0x0800,
                            chunk_size=0x0800,
                            battery_voltage=12.6,
                        )
                        self._boot = in_bootloader

                    def identify_ecu(self, connection: object = None) -> FlashEcuIdentity:
                        base = super().identify_ecu(connection)
                        return FlashEcuIdentity(
                            ecu_id=base.ecu_id,
                            rom_id=base.rom_id,
                            mcu=base.mcu,
                            rom_size=base.rom_size,
                            protocol=base.protocol,
                            battery_voltage=base.battery_voltage,
                            in_bootloader=self._boot,
                        )

                freg_switch = FlashRegistry(
                    (
                        _CustomIdSim(
                            b"\x11" * 0x1000, provider_id="target.a", rom_id="TARGET_A_ROM"
                        ),
                        _CustomIdSim(rom_small, provider_id="target.b", rom_id="TARGET_B_ROM"),
                        _CustomIdSim(
                            b"\x22" * 0x1000,
                            provider_id="target.boot",
                            rom_id="BOOT_ROM",
                            in_bootloader=True,
                        ),
                    )
                )
                dlg_sw = FlashDialog(
                    freg_switch,
                    active_rom_bytes=rom_small,
                    active_rom_definition=rom_small_def,
                    active_rom_label="target_b.bin",
                    supersessions={"TARGET_A_ROM->TARGET_B_ROM": sup_entry},
                    parent=win,
                )
                try:
                    self.assertTrue(dlg_sw.select_provider("target.a"))
                    self.assertTrue(dlg_sw.start_identify())
                    self.assertIsNotNone(dlg_sw.wait_for_operation())
                    self.assertIn("TARGET_A_ROM", dlg_sw.ecu_id_badge.text())
                    self.assertIn("12.60 V", dlg_sw.ecu_vbat_badge.text())
                    self.assertFalse(dlg_sw._last_size_ok)
                    self.assertIn("Size mismatch", dlg_sw.check_size_badge.text())
                    self.assertTrue(dlg_sw._last_rom_id_mismatch)
                    self.assertFalse(dlg_sw.check_id_badge.isHidden())
                    self.assertIn("TARGET_A_ROM", dlg_sw.check_id_badge.text())
                    self.assertFalse(dlg_sw.supersession_detail_label.isHidden())
                    dlg_sw.allow_supersession_checkbox.setChecked(True)

                    # Switch Target to target.b: header identity, mismatch badges, and opt-in reset.
                    self.assertTrue(dlg_sw.select_provider("target.b"))
                    self.assertIsNone(dlg_sw._last_identity)
                    self.assertIsNone(dlg_sw._last_voltage)
                    self.assertEqual(dlg_sw.ecu_id_badge.text(), "ECU: Not probed")
                    self.assertEqual(dlg_sw.ecu_id_badge.toolTip(), "")
                    self.assertTrue(dlg_sw.ecu_boot_badge.isHidden())
                    self.assertEqual(dlg_sw.ecu_vbat_badge.text(), "VBAT: --")
                    self.assertTrue(dlg_sw._last_size_ok)
                    self.assertEqual(dlg_sw._last_size_blocker, "")
                    self.assertIn("Size: 2 KB", dlg_sw.check_size_badge.text())
                    self.assertFalse(dlg_sw._last_rom_id_mismatch)
                    self.assertEqual(dlg_sw._last_rom_id_warning, "")
                    self.assertTrue(dlg_sw.check_id_badge.isHidden())
                    self.assertTrue(dlg_sw.supersession_detail_label.isHidden())
                    self.assertFalse(dlg_sw.allow_supersession_checkbox.isChecked())

                    # Switching from a bootloader-identified target clears the Bootloader badge.
                    self.assertTrue(dlg_sw.select_provider("target.boot"))
                    self.assertTrue(dlg_sw.start_identify())
                    self.assertIsNotNone(dlg_sw.wait_for_operation())
                    self.assertFalse(dlg_sw.ecu_boot_badge.isHidden())
                    self.assertTrue(dlg_sw.select_provider("target.b"))
                    self.assertTrue(dlg_sw.ecu_boot_badge.isHidden())
                    self.assertEqual(dlg_sw.ecu_id_badge.text(), "ECU: Not probed")
                finally:
                    dlg_sw.cleanup_signals()
                    dlg_sw.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
