"""Offscreen PySide6 tests for Settings, transport discovery, auto-connect, and auto-update."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import tempfile
import threading
import time
import unittest
import urllib.error
from dataclasses import replace
from email.message import Message
from pathlib import Path
from typing import Any, cast
from unittest import mock

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QTextDocument

from nulz import GITHUB_REPO, PRODUCT_SLUG, cli, logfile, model, settings, updater
from nulz.inbox import Origin
from nulz.mcp.bridge import CanTxApprovalDecision, CanTxConfirmationRequest
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.dialogs import SettingsDialog, UpdateDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.replay import ReplayProgress
from nulz.transport import (
    DiscoveredDevice,
    J2534Transport,
    PythonCanTransport,
    SerialKlineTransport,
    TransportRegistry,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class QtWorkbenchSettingsAndUpdateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_settings_dialog_transport_provider_discovery_and_session_only_safety(self) -> None:
        fake_j2534 = J2534Transport(
            registry_reader=lambda: [
                (
                    r"SOFTWARE\PassThruSupport.04.04",
                    "OpenPort 2.0",
                    {
                        "Name": "Tactrix OpenPort 2.0",
                        "Vendor": "Tactrix",
                        "FunctionLibrary": r"C:\Windows\System32\op20pt64.dll",
                        "CAN": 1,
                        "ISO15765": 1,
                    },
                ),
                (
                    r"SOFTWARE\WOW6432Node\PassThruSupport.04.04",
                    "SM2PRO",
                    {
                        "Name": "SM2 USB",
                        "Vendor": "Scanmatik",
                        "FunctionLibrary": r"C:\Program Files (x86)\Scanmatik\smj2534.dll",
                        "CAN": 1,
                        "ISO15765": 1,
                        "ISO14230": 1,
                    },
                ),
            ],
            allow_bridged_32bit=True,
        )
        fake_serial = SerialKlineTransport(
            serial_factory=lambda _p, _b, _t: None,
            port_lister=lambda: [("/dev/ttyUSB0", "FTDI KKL")],
        )
        reg = TransportRegistry((PythonCanTransport(), fake_j2534, fake_serial))

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                dlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    provider_id="python-can",
                    interface="pcan",
                    bitrate=500_000,
                    transport_registry=reg,
                    initial_section="connection",
                    parent=win,
                )
                # Direct navigation to Connection section via initial_section="connection".
                self.assertEqual(dlg.nav_list.currentRow(), dlg._conn_tab_index)
                # Unified Connection dialog includes ALL ECU/bus adapters (including serial-kline)
                # and removes the ambiguous non-CAN protocol banner.
                self.assertGreaterEqual(dlg.provider_combo.findData("serial-kline"), 0)
                self.assertFalse(hasattr(dlg, "conn_capability_label"))
                self.assertTrue(dlg.browse_dll_btn.isHidden())
                self.assertFalse(dlg.interface_combo.isHidden())
                self.assertFalse(dlg.bitrate_combo.isHidden())
                can_rates = [
                    dlg.bitrate_combo.itemData(i) for i in range(dlg.bitrate_combo.count())
                ]
                self.assertEqual(can_rates, [500_000, 250_000, 125_000, 1_000_000])
                # Switch to J2534 provider: auto-scans installed 64-bit and 32-bit DLLs,
                # clears stale PCAN channel, shows Browse..., and hides protocol selector.
                j_idx = dlg.provider_combo.findData("j2534")
                self.assertGreaterEqual(j_idx, 0)
                dlg.provider_combo.setCurrentIndex(j_idx)
                self.assertFalse(dlg.browse_dll_btn.isHidden())
                self.assertTrue(dlg.interface_combo.isHidden())
                self.assertEqual(dlg._selected_interface_id(), "can")
                self.assertLess(dlg.interface_combo.findData("iso15765"), 0)
                self.assertLess(dlg.interface_combo.findData("iso14230"), 0)
                self.assertLess(dlg.interface_combo.findData("iso9141"), 0)
                self.assertFalse(dlg.bitrate_combo.isHidden())
                self.assertEqual(
                    [dlg.bitrate_combo.itemData(i) for i in range(dlg.bitrate_combo.count())],
                    [500_000, 250_000, 125_000, 1_000_000],
                )
                # Auto-scan discovered both 64-bit and 32-bit WOW6432Node DLLs immediately.
                self.assertEqual(dlg.channel_combo.count(), 2)
                self.assertEqual(dlg.channel_combo.currentText(), "Tactrix OpenPort 2.0 (Tactrix)")
                self.assertIn("[32-bit]", dlg.channel_combo.itemText(1))
                # Empty J2534 channel is rejected cleanly without substituting PCAN_USBBUS1.
                dlg.channel_combo.setCurrentIndex(-1)
                dlg.channel_combo.setCurrentText("")
                dlg._on_apply()
                self.assertIsNone(dlg.result_value)
                self.assertFalse(dlg.error_label.isHidden())

                # Manual scan_adapters() still refreshes discovered 64-bit and 32-bit DLLs.
                found = dlg.scan_adapters()
                self.assertEqual(len(found), 2)
                self.assertEqual(dlg.channel_combo.currentText(), "Tactrix OpenPort 2.0 (Tactrix)")
                self.assertIn("[32-bit]", dlg.channel_combo.itemText(1))

                # Switch to serial-kline from a non-default CAN bitrate (250k): auto-scan discovers
                # serial port, live CAN rows stay hidden, and Apply does NOT leak 250000 into
                # SerialKlineTransport (uses DEFAULT_BITRATE sentinel so serial uses default baud).
                dlg.provider_combo.setCurrentIndex(dlg.provider_combo.findData("python-can"))
                dlg.bitrate_combo.setCurrentText("250000")
                sk_idx = dlg.provider_combo.findData("serial-kline")
                dlg.provider_combo.setCurrentIndex(sk_idx)
                self.assertTrue(dlg.browse_dll_btn.isHidden())
                self.assertTrue(dlg.interface_combo.isHidden())
                self.assertTrue(dlg.bitrate_combo.isHidden())
                self.assertTrue(dlg.passive_can_check.isHidden())
                self.assertEqual(dlg._selected_interface_id(), "kline")
                self.assertEqual(dlg.channel_combo.currentText(), "/dev/ttyUSB0")
                self.assertEqual(dlg.scan_adapters()[0].channel, "/dev/ttyUSB0")
                conn_kline = dlg._validate_connection_inputs()
                self.assertIsNotNone(conn_kline)
                assert conn_kline is not None
                self.assertEqual(conn_kline[:3], ("serial-kline", "kline", "/dev/ttyUSB0"))
                self.assertEqual(conn_kline[4], 500_000)
                opened_serial_bauds: list[int] = []

                class _FakeSerial:
                    def close(self) -> None:
                        pass

                sk_check = SerialKlineTransport(
                    serial_factory=lambda _p, baud, _t: (
                        opened_serial_bauds.append(baud) or _FakeSerial()
                    )
                )
                from nulz.transport.base import TransportConfig

                sk_conn = sk_check.open(
                    TransportConfig(
                        provider_id=conn_kline[0],
                        interface=conn_kline[1],
                        channel=conn_kline[2],
                        bitrate=conn_kline[4],
                    )
                )
                sk_conn.close()
                self.assertEqual(opened_serial_bauds, [4_800])

                # Switching back to python-can must NOT carry over K-Line or J2534 channel
                # and must NOT inject nonexistent PCAN_USBBUS1..4 presets into the dropdown.
                py_idx = dlg.provider_combo.findData("python-can")
                self.assertGreaterEqual(py_idx, 0)
                dlg.provider_combo.setCurrentIndex(py_idx)
                self.assertFalse(dlg.interface_combo.isHidden())
                self.assertFalse(dlg.bitrate_combo.isHidden())
                self.assertFalse(dlg.passive_can_check.isHidden())
                self.assertTrue(dlg.interface_combo.isEditable())
                self.assertEqual(dlg.interface_combo.currentText(), "pcan")
                self.assertEqual(dlg.channel_combo.currentText(), "")
                self.assertEqual(dlg.channel_combo.count(), 0)

                # Regression: selecting a discovered PCAN_USBBUS2 while on kvaser must NOT clobber
                # the channel back to PCAN_USBBUS1 via _on_interface_changed().
                dlg.interface_combo.setCurrentText("kvaser")
                self.assertEqual(dlg.channel_combo.currentText(), "0")
                dlg.channel_combo.blockSignals(True)
                dlg.channel_combo.clear()
                dlg.channel_combo.addItem(
                    "1",
                    DiscoveredDevice(
                        provider_id="python-can",
                        interface="kvaser",
                        channel="1",
                        label="kvaser: 1",
                        protocol_hint="can",
                    ),
                )
                dlg.channel_combo.addItem(
                    "PCAN_USBBUS2",
                    DiscoveredDevice(
                        provider_id="python-can",
                        interface="pcan",
                        channel="PCAN_USBBUS2",
                        label="pcan: PCAN_USBBUS2",
                        protocol_hint="can",
                    ),
                )
                dlg.channel_combo.setCurrentIndex(0)
                dlg.channel_combo.blockSignals(False)
                dlg.channel_combo.setCurrentIndex(1)
                self.assertEqual(dlg.interface_combo.currentText(), "pcan")
                self.assertEqual(dlg.channel_combo.currentText(), "PCAN_USBBUS2")
                dlg.channel_combo.setCurrentIndex(0)
                self.assertEqual(dlg.interface_combo.currentText(), "kvaser")
                self.assertEqual(dlg.channel_combo.currentText(), "1")
                dlg.interface_combo.setCurrentText("pcan")
                self.assertEqual(dlg.channel_combo.currentText(), "PCAN_USBBUS1")

                # Switch back to J2534, scan, select the 32-bit driver, and apply CAN bitrate.
                dlg.provider_combo.setCurrentIndex(j_idx)
                self.assertEqual(dlg._selected_interface_id(), "can")
                self.assertEqual(dlg._parse_bitrate(), 250_000)
                dlg.scan_adapters()
                dlg.channel_combo.setCurrentIndex(1)
                self.assertEqual(dlg._selected_interface_id(), "can")
                dlg.bitrate_combo.setCurrentText("250000")
                dlg._on_apply()
                self.assertIsNotNone(dlg.result_value)
                assert dlg.result_value is not None
                self.assertEqual(dlg.result_value.provider_id, "j2534")
                self.assertEqual(dlg.result_value.interface, "can")
                self.assertEqual(
                    dlg.result_value.channel,
                    r"C:\Program Files (x86)\Scanmatik\smj2534.dll",
                )
                self.assertIn("SM2 USB", dlg.result_value.channel_label)
                self.assertIn("[32-bit]", dlg.result_value.channel_label)
                self.assertEqual(dlg.result_value.bitrate, 250_000)

                # QtWorkbenchBridge.sync_source_mode updates fields and stop_source revokes grants.
                qt_bridge = QtWorkbenchBridge(win)
                try:
                    qt_bridge.sync_source_mode(
                        provider_id="python-can",
                        interface="virtual",
                        channel="vcan_qt_sync",
                        bitrate=250_000,
                        ack=True,
                        demo=False,
                    )
                    self.assertEqual(win._transport_provider, "python-can")
                    self.assertEqual(win._transport_interface, "virtual")
                    self.assertEqual(win._channel, "vcan_qt_sync")
                    self.assertEqual(win._bitrate, 250_000)
                    qt_bridge.can_tx_gate().evaluate(
                        CanTxConfirmationRequest(
                            kind="send_frames",
                            action="send_can_frames",
                            rationale="seed qt grant",
                            interface="python-can:virtual:vcan_qt_sync",
                            bitrate=250_000,
                            ack_mode=True,
                            tx_ids=(0x7E0,),
                            source_generation=win.controller.generation,
                        ),
                        lambda _r: CanTxApprovalDecision("approve_session_ids"),
                    )
                    self.assertEqual(qt_bridge.can_tx_gate().granted_tx_ids(), (0x7E0,))
                    win.controller.stop_source()
                    self.assertEqual(qt_bridge.can_tx_gate().granted_tx_ids(), ())
                finally:
                    qt_bridge.close()

                # Custom python-can backend is preserved when reopening SettingsDialog.
                dlg_custom = SettingsDialog(
                    theme="dark",
                    channel="can0",
                    ack=False,
                    demo=False,
                    record_trc=False,
                    provider_id="python-can",
                    interface="ixxat",
                    bitrate=500_000,
                    transport_registry=reg,
                    parent=win,
                )
                self.assertEqual(dlg_custom.interface_combo.currentText(), "ixxat")

                # Unified architecture: legacy PCAN quick-menu setter is removed;
                # manually browsed J2534 DLL keeps full editable path in Settings -> Connection.
                self.assertFalse(hasattr(win, "set_interface_channel"))
                win._transport_provider = "j2534"
                win._transport_interface = "iso14230"
                win._channel = r"C:\Program Files (x86)\Vendor\custom32.dll"
                self.assertEqual(win._cached_channel_display_label(), "")
                self.assertEqual(win._format_channel_display(), "custom32.dll")

                # Session-only safety: persisting settings.json never writes any transport key.
                win.controller.store_settings(theme="day")
                win.controller.wait_background(2.0)
                self.assertTrue(settings_path.is_file())
                saved_doc = json.loads(settings_path.read_text(encoding="utf-8"))
                for forbidden in settings.FORBIDDEN_PERSISTED_KEYS:
                    self.assertNotIn(forbidden, saved_doc)

                # Metric / Imperial display unit switching updates catalog, readouts, and menu,
                # while alerts continue evaluating against canonical base units.
                self.assertEqual(win.controller.settings.unit_system, "metric")
                win.controller.model.ingest_snapshot(
                    model.SnapshotRecord(timestamp=1.0, values={"coolant_temp_c": 90.0}),
                    now=1.0,
                )
                win.set_unit_system("imperial")
                self.assertEqual(win.controller.settings.unit_system, "imperial")
                assert win.controller.catalog is not None
                self.assertEqual(win.controller.catalog.unit_for("coolant_temp_c"), "degF")
                self.assertEqual(win.controller.catalog.unit_for("vehicle_speed_kmh"), "mph")
                val_f = win.controller.metric_value("coolant_temp_c")
                val_c = win.controller.metric_value("coolant_temp_c", convert_units=False)
                assert isinstance(val_f, (int, float))
                assert isinstance(val_c, (int, float))
                self.assertAlmostEqual(float(val_f), 194.0, places=1)
                self.assertAlmostEqual(float(val_c), 90.0, places=1)
                self.assertAlmostEqual(
                    win.controller.convert_display_value("coolant_temp_c", 100.0), 212.0, places=1
                )
                self.assertTrue(win._menu_actions["view.units.imperial"].isChecked())
                self.assertFalse(win._menu_actions["view.units.metric"].isChecked())
                # Direct controller unit change resyncs ChannelCatalogDock on refresh_values().
                win.controller.set_channel_unit("coolant_temp_c", "degC")
                win.channel_dock.refresh_values(win.controller)
                self.assertIs(win.channel_dock._catalog, win.controller.catalog)
                self.assertEqual(win.controller.catalog.unit_for("coolant_temp_c"), "degC")
                win.set_unit_system("metric")
                self.assertEqual(win.controller.catalog.unit_for("coolant_temp_c"), "degC")
                self.assertTrue(win._menu_actions["view.units.metric"].isChecked())

                # Invalid bitrate is rejected cleanly without accepting the dialog.
                dlg_bad = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    transport_registry=reg,
                    parent=win,
                )
                dlg_bad.bitrate_combo.setCurrentText("not-a-baud")
                dlg_bad._on_apply()
                self.assertIsNone(dlg_bad.result_value)
                self.assertFalse(dlg_bad.error_label.isHidden())
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_auto_update_dialog_safety_gating_skip_channel_and_settings_integration(self) -> None:
        asset_bytes = b"verified-installer-binary-content"
        good_sha = hashlib.sha256(asset_bytes).hexdigest()
        bad_sha = "f" * 64
        asset_name = f"{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe"
        asset_url = f"https://github.com/{GITHUB_REPO}/releases/download/v15.0.0/{asset_name}"
        sums_url = f"https://github.com/{GITHUB_REPO}/releases/download/v15.0.0/SHA256SUMS.txt"
        api_url = (
            f"https://api.github.com/repos/{GITHUB_REPO}/releases"
            f"?per_page={updater.DEFAULT_RELEASES_PER_PAGE}"
        )
        rc_asset = f"{PRODUCT_SLUG}-v15.1.0-rc.1-windows-x64-setup.exe"
        releases_payload = json.dumps(
            [
                {
                    "tag_name": "v15.1.0-rc.1",
                    "name": "v15.1.0-rc.1",
                    "draft": False,
                    "prerelease": True,
                    "published_at": "2026-12-14T12:00:00Z",
                    "html_url": f"https://github.com/{GITHUB_REPO}/releases/tag/v15.1.0-rc.1",
                    "body": "## Pre-release RC1",
                    "assets": [
                        {
                            "name": rc_asset,
                            "browser_download_url": (
                                f"https://github.com/{GITHUB_REPO}/releases/download/"
                                f"v15.1.0-rc.1/{rc_asset}"
                            ),
                            "size": len(asset_bytes),
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": (
                                f"https://github.com/{GITHUB_REPO}/releases/download/"
                                "v15.1.0-rc.1/SHA256SUMS.txt"
                            ),
                            "size": 120,
                        },
                    ],
                },
                {
                    "tag_name": "v15.0.0",
                    "name": "v15.0.0",
                    "draft": False,
                    "prerelease": False,
                    "published_at": "2026-12-14T10:00:00Z",
                    "html_url": f"https://github.com/{GITHUB_REPO}/releases/tag/v15.0.0",
                    "body": (
                        "Build from commit `7b62e358f626b4718413aa4f1cae6e0fed908852`.\n\n"
                        "Changes since `build-20261214-170343-2307e1f7`.\n\n"
                        "## Highlights\n"
                        "- Verified auto-update (`7b62e358f`)\n\n"
                        "## Artifacts\n\n"
                        "| Artifact | File | SHA-256 |\n"
                        "| --- | --- | --- |\n"
                        "| Windows | `setup.exe` | `deadbeef` |\n\n"
                        "The checksums are also available in `SHA256SUMS.txt`."
                    ),
                    "assets": [
                        {
                            "name": asset_name,
                            "browser_download_url": asset_url,
                            "size": len(asset_bytes),
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": sums_url,
                            "size": 120,
                        },
                    ],
                },
            ]
        ).encode("utf-8")

        class _FakeResp:
            def __init__(self, data: bytes) -> None:
                self._buf = io.BytesIO(data)
                self.headers = {"Content-Length": str(len(data))}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *_a: object):
                self._buf.close()

        class _FakeOpener:
            def __init__(self, routes: dict[str, bytes]) -> None:
                self._routes = routes

            def open(self, req: Any, timeout: float = 10.0) -> _FakeResp:
                del timeout
                if req.full_url not in self._routes:
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", Message(), None)
                return _FakeResp(self._routes[req.full_url])

        def _wait_until(predicate: Any, timeout_s: float = 3.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                self.app.processEvents()
                if predicate():
                    return
                time.sleep(0.01)
            self.fail("timed out waiting for async update dialog condition")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                win.controller.store_settings(update_channel="stable")
                # Menu exposes Help -> Check for Updates... and suppresses background check.
                self.assertIn("app.check_updates", win._menu_actions)
                self.assertEqual(
                    win._menu_actions["app.check_updates"].text(), "Check for Updates..."
                )
                self.assertFalse(win._maybe_start_background_update_check(qpa_platform="offscreen"))

                win_target = updater.PlatformTarget("windows", "x64", True, "Windows x64")

                # Point staging root inside tmp BEFORE any download_and_verify call.
                with mock.patch.object(
                    updater, "default_staging_root", return_value=root / "staging"
                ):
                    # 1. SHA-256 mismatch fails closed in UpdateDialog without VerifiedDownload.
                    bad_client = updater.UpdateClient(
                        repo=GITHUB_REPO,
                        current_version="14.9.0",
                        platform_target=win_target,
                        is_packaged=True,
                        opener_factory=lambda _fn: _FakeOpener(
                            {
                                api_url: releases_payload,
                                sums_url: f"{bad_sha}  {asset_name}\n".encode("ascii"),
                                asset_url: asset_bytes,
                            }
                        ),
                    )
                    dlg_bad = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=bad_client,
                        parent=win,
                    )
                    try:
                        _wait_until(
                            lambda: dlg_bad.current_result is not None and not dlg_bad._checking
                        )
                        assert dlg_bad.current_result is not None
                        self.assertTrue(dlg_bad.current_result.update_available)
                        self.assertIn("15.0.0", dlg_bad.status_label.text())
                        self.assertEqual(dlg_bad.action_btn.text(), "Download && Update")
                        self.assertNotIn("installed:", dlg_bad.status_label.text().lower())
                        self.assertNotIn("30 min", dlg_bad.auto_check_box.text().lower())
                        self.assertTrue(dlg_bad.asset_label.isHidden())
                        self.assertFalse(dlg_bad.notes_browser.isHidden())
                        notes_text = dlg_bad.notes_browser.toPlainText()
                        self.assertIn("Verified auto-update", notes_text)
                        self.assertNotIn("Build from commit", notes_text)
                        self.assertNotIn("Artifacts", notes_text)
                        self.assertNotIn("SHA256SUMS", notes_text)
                        self.assertNotIn("7b62e358f", notes_text)
                        # Notes browser must block local file:// resource loading.
                        self.assertIsNone(
                            dlg_bad.notes_browser.loadResource(
                                int(QTextDocument.ResourceType.ImageResource),
                                QUrl("file:///etc/hosts"),
                            )
                        )
                        dlg_bad.start_download()
                        _wait_until(
                            lambda: (
                                not dlg_bad._downloading
                                and "failed" in dlg_bad.progress_detail.text().lower()
                            )
                        )
                        self.assertIsNone(dlg_bad.verified_download)
                    finally:
                        dlg_bad.reject()
                        dlg_bad.deleteLater()

                    # 2. Valid download + safety blocker + close-guard cancel BEFORE spawn.
                    safety_box = [updater.InstallSafetyState(recording=True)]
                    confirm_box = [False]
                    installed_calls: list[updater.VerifiedDownload] = []
                    quit_calls: list[bool] = []
                    saved_prefs: list[tuple[bool, str, str]] = []
                    good_client = updater.UpdateClient(
                        repo=GITHUB_REPO,
                        current_version="14.9.0",
                        platform_target=win_target,
                        is_packaged=True,
                        opener_factory=lambda _fn: _FakeOpener(
                            {
                                api_url: releases_payload,
                                sums_url: f"{good_sha}  {asset_name}\n".encode("ascii"),
                                asset_url: asset_bytes,
                            }
                        ),
                    )

                    def _save_prefs(a: bool, c: str, s: str) -> None:
                        saved_prefs.append((a, c, s))
                        win._save_update_preferences(a, c, s)

                    dlg_ok = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=good_client,
                        safety_provider=lambda: safety_box[0],
                        on_save_preferences=_save_prefs,
                        on_confirm_quit=lambda: confirm_box[0],
                        on_install_verified=lambda dl, _st: (
                            installed_calls.append(dl),
                            updater.LaunchInstallResult(should_quit=True, message="Launched"),
                        )[1],
                        on_request_quit=lambda: quit_calls.append(True),
                        parent=win,
                    )
                    try:
                        _wait_until(
                            lambda: dlg_ok.current_result is not None and not dlg_ok._checking
                        )
                        assert dlg_ok.current_result is not None
                        # Background discovery updates menu label and rejects stale results.
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIn("15.0.0", win._menu_actions["app.check_updates"].text())
                        # Guard: active UpdateDialog suppresses background notification overwrite.
                        prev_avail = win._available_update
                        win._active_update_dialog = dlg_ok
                        try:
                            win._available_update = None
                            win._on_background_update_found(dlg_ok.current_result)
                            self.assertIsNone(win._available_update)
                        finally:
                            win._active_update_dialog = None
                            win._available_update = prev_avail
                        # Guard: wrong channel, auto_check=False, skipped version all rejected.
                        win.controller.store_settings(update_channel="prerelease")
                        win._available_update = None
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIsNone(win._available_update)
                        win.controller.store_settings(
                            update_channel="stable", auto_check_updates=False
                        )
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIsNone(win._available_update)
                        win.controller.store_settings(
                            auto_check_updates=True, skipped_version="15.0.0"
                        )
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIsNone(win._available_update)
                        win.controller.store_settings(skipped_version="")
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIsNotNone(win._available_update)

                        # Untrusted status/asset/safety/progress labels force PlainText.
                        for lbl in (
                            dlg_ok.status_label,
                            dlg_ok.safety_banner,
                            dlg_ok.asset_label,
                            dlg_ok.progress_detail,
                        ):
                            self.assertEqual(lbl.textFormat(), Qt.TextFormat.PlainText)

                        # Release-notes anchor filter blocks file://, http://, javascript:.
                        opened_urls: list[str] = []

                        def _capture_url(u: QUrl) -> bool:
                            opened_urls.append(u.toString())
                            return True

                        with mock.patch.object(QDesktopServices, "openUrl", _capture_url):
                            for bad_link in (
                                "file:///etc/hosts",
                                "javascript:alert(1)",
                                f"http://github.com/{GITHUB_REPO}",
                                "https://evil.example/payload",
                            ):
                                dlg_ok._on_anchor_clicked(QUrl(bad_link))
                            self.assertEqual(opened_urls, [])
                            ok_url = f"https://github.com/{GITHUB_REPO}/releases/tag/v15.0.0"
                            dlg_ok._on_anchor_clicked(QUrl(ok_url))
                            self.assertEqual(opened_urls, [ok_url])

                        # Download verifies SHA-256, but install is blocked while recording.
                        self.assertEqual(dlg_ok.action_btn.text(), "Download && Update")
                        dlg_ok.start_download()
                        _wait_until(
                            lambda: dlg_ok.verified_download is not None and not dlg_ok._downloading
                        )
                        self.assertNotIn("SHA-256", dlg_ok.progress_detail.text())
                        self.assertIn("Ready to install v15.0.0", dlg_ok.progress_detail.text())
                        self.assertEqual(dlg_ok.action_btn.text(), "Install && Restart")
                        self.assertFalse(dlg_ok.safety_banner.isHidden())
                        self.assertFalse(dlg_ok.action_btn.isEnabled())
                        self.assertEqual(installed_calls, [])
                        dlg_ok._launch_verified_download()
                        self.assertEqual(installed_calls, [])

                        # Stopping recording unblocks Install & Restart, cancelled close aborts.
                        safety_box[0] = updater.InstallSafetyState()
                        dlg_ok._sync_ui_state()
                        self.assertTrue(dlg_ok.safety_banner.isHidden())
                        self.assertTrue(dlg_ok.action_btn.isEnabled())
                        dlg_ok._launch_verified_download()
                        self.assertEqual(installed_calls, [])
                        self.assertEqual(quit_calls, [])
                        self.assertIn("cancelled", dlg_ok.progress_detail.text().lower())
                        self.assertTrue(dlg_ok.progress_bar.isHidden())

                        # Approving close-guard proceeds to install and requests quit.
                        confirm_box[0] = True
                        dlg_ok._launch_verified_download()
                        self.assertEqual(len(installed_calls), 1)
                        self.assertEqual(quit_calls, [True])
                    finally:
                        dlg_ok.deleteLater()

                    # 2a. One-click "Download & Update" with no blockers auto-launches install.
                    auto_installed: list[updater.VerifiedDownload] = []
                    auto_quits: list[bool] = []
                    dlg_auto = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=good_client,
                        safety_provider=updater.InstallSafetyState,
                        on_confirm_quit=lambda: True,
                        on_install_verified=lambda dl, _st: (
                            auto_installed.append(dl),
                            updater.LaunchInstallResult(should_quit=True, message="Launched"),
                        )[1],
                        on_request_quit=lambda: auto_quits.append(True),
                        parent=win,
                    )
                    try:
                        _wait_until(
                            lambda: dlg_auto.current_result is not None and not dlg_auto._checking
                        )
                        self.assertEqual(dlg_auto.action_btn.text(), "Download && Update")
                        self.assertTrue(dlg_auto.action_btn.isEnabled())
                        dlg_auto.action_btn.click()
                        _wait_until(lambda: bool(auto_installed) and dlg_auto.quit_requested)
                        self.assertEqual(len(auto_installed), 1)
                        self.assertEqual(auto_quits, [True])
                    finally:
                        dlg_auto.deleteLater()

                    # 2b. Up-to-date state hides changelog, asset summary, and release-page clutter.
                    up_to_date_client = updater.UpdateClient(
                        repo=GITHUB_REPO,
                        current_version="15.0.0",
                        platform_target=win_target,
                        is_packaged=True,
                        opener_factory=lambda _fn: _FakeOpener({api_url: releases_payload}),
                    )
                    dlg_cur = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=up_to_date_client,
                        parent=win,
                    )
                    try:
                        _wait_until(
                            lambda: dlg_cur.current_result is not None and not dlg_cur._checking
                        )
                        assert dlg_cur.current_result is not None
                        self.assertFalse(dlg_cur.current_result.update_available)
                        self.assertTrue(dlg_cur.notes_browser.isHidden())
                        self.assertEqual(dlg_cur.notes_browser.toPlainText(), "")
                        self.assertTrue(dlg_cur.asset_label.isHidden())
                        self.assertTrue(dlg_cur.open_page_btn.isHidden())
                        self.assertIn("up to date", dlg_cur.status_label.text().lower())
                    finally:
                        dlg_cur.reject()
                        dlg_cur.deleteLater()

                    # 3. Channel switch clears stale result; Skip Version persists and clears badge.
                    dlg_pref = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=good_client,
                        on_save_preferences=win._save_update_preferences,
                        parent=win,
                    )
                    try:
                        _wait_until(
                            lambda: dlg_pref.current_result is not None and not dlg_pref._checking
                        )
                        pre_idx = dlg_pref.channel_combo.findData("prerelease")
                        dlg_pref.channel_combo.setCurrentIndex(pre_idx)
                        _wait_until(
                            lambda: (
                                dlg_pref.current_result is not None
                                and dlg_pref.current_result.latest is not None
                                and dlg_pref.current_result.latest.version == "15.1.0-rc.1"
                                and not dlg_pref._checking
                            )
                        )
                        dlg_pref._on_skip_version()
                        self.assertEqual(win.controller.settings.update_channel, "prerelease")
                        self.assertEqual(win.controller.settings.skipped_version, "15.1.0-rc.1")
                        self.assertIsNone(win._available_update)
                        self.assertEqual(
                            win._menu_actions["app.check_updates"].text(), "Check for Updates..."
                        )
                    finally:
                        dlg_pref.deleteLater()

                    # 4. Download cancellation race never deadlocks, and cleanup always runs.
                    for mode in ("race_finish", "race_error"):
                        with self.subTest(cancel_race=mode):
                            entered = threading.Event()
                            proceed = threading.Event()

                            class _RaceClient(updater.UpdateClient):
                                def __init__(
                                    self,
                                    *,
                                    race_mode: str,
                                    entered_ev: threading.Event,
                                    proceed_ev: threading.Event,
                                    **kw: Any,
                                ) -> None:
                                    super().__init__(**kw)
                                    self._race_mode = race_mode
                                    self._entered = entered_ev
                                    self._proceed = proceed_ev

                                def download_and_verify(
                                    self, release: Any, **kwargs: Any
                                ) -> updater.VerifiedDownload:
                                    del kwargs
                                    self._entered.set()
                                    self._proceed.wait(timeout=2.0)
                                    if self._race_mode == "race_error":
                                        raise updater.NetworkUpdateError(
                                            "simulated late network error"
                                        )
                                    return updater.VerifiedDownload(
                                        release=release,
                                        asset=release.platform_asset,
                                        path=Path(tmp) / asset_name,
                                        sha256=good_sha,
                                        size=len(asset_bytes),
                                    )

                            race_client = _RaceClient(
                                race_mode=mode,
                                entered_ev=entered,
                                proceed_ev=proceed,
                                repo=GITHUB_REPO,
                                current_version="14.9.0",
                                platform_target=win_target,
                                is_packaged=True,
                                opener_factory=lambda _fn: _FakeOpener({api_url: releases_payload}),
                            )
                            dlg_race = UpdateDialog(
                                auto_check_updates=True,
                                update_channel="stable",
                                skipped_version="",
                                initial_result=dlg_ok.current_result,
                                auto_start_check=False,
                                client=race_client,
                                parent=win,
                            )
                            try:
                                dlg_race.start_download()
                                self.assertTrue(entered.wait(timeout=2.0))
                                # Escape/reject during download cancels instead of closing.
                                dlg_race.reject()
                                self.assertTrue(dlg_race._downloading)
                                proceed.set()
                                _wait_until(lambda d=dlg_race: not d._downloading)
                                self.assertIn("cancelled", dlg_race.progress_detail.text().lower())
                                self.assertIsNone(dlg_race.verified_download)
                                # Now dialog closes cleanly without deadlock.
                                dlg_race.reject()
                            finally:
                                dlg_race.deleteLater()

                    # PreparedUpdate.cleanup() removes staged dir on cancel or exception.
                    for quit_behavior in ("cancel", "raise"):
                        with self.subTest(prepared_cleanup=quit_behavior):
                            stage_dir = Path(tmp) / f"staged-{quit_behavior}"
                            stage_dir.mkdir(parents=True, exist_ok=True)
                            (stage_dir / "marker").write_text("x", encoding="utf-8")
                            fake_dl_path = Path(tmp) / asset_name
                            fake_dl_path.write_bytes(asset_bytes)
                            assert (
                                dlg_ok.current_result is not None
                                and dlg_ok.current_result.latest is not None
                            )
                            rel_obj = dlg_ok.current_result.latest
                            assert rel_obj.platform_asset is not None
                            fake_verified = updater.VerifiedDownload(
                                release=rel_obj,
                                asset=rel_obj.platform_asset,
                                path=fake_dl_path,
                                sha256=good_sha,
                                size=len(asset_bytes),
                            )
                            fake_prepared = updater.PreparedUpdate(
                                download=fake_verified,
                                command=("true",),
                                should_quit=True,
                                message="Staged",
                                spawn_kwargs={},
                                cleanup_dir=stage_dir,
                            )

                            def _confirm(behavior: str = quit_behavior) -> bool:
                                if behavior == "raise":
                                    raise RuntimeError("boom in confirm")
                                return False

                            dlg_clean = UpdateDialog(
                                auto_check_updates=True,
                                update_channel="stable",
                                skipped_version="",
                                initial_result=dlg_ok.current_result,
                                auto_start_check=False,
                                client=good_client,
                                on_confirm_quit=_confirm,
                                parent=win,
                            )
                            try:
                                # Expanded dialog opens wide (700-740 px) and clamped to screen.
                                self.assertGreaterEqual(dlg_clean.width(), 700)
                                self.assertLessEqual(dlg_clean.width(), 740)
                                self.assertGreaterEqual(dlg_clean.height(), 560)
                                dlg_clean._verified_download = fake_verified
                                with mock.patch(
                                    "nulz.qt_ui.dialogs.update_dialog.prepare_verified_update",
                                    return_value=fake_prepared,
                                ):
                                    if quit_behavior == "raise":
                                        with self.assertRaises(RuntimeError):
                                            dlg_clean._launch_verified_download()
                                    else:
                                        dlg_clean._launch_verified_download()
                                self.assertFalse(stage_dir.exists())
                            finally:
                                dlg_clean.deleteLater()

                    # 5. confirm_close_for_update() defers workspace discard safely.
                    win._saved_workspace = win._workspace
                    with (
                        mock.patch.object(win, "is_workspace_dirty", return_value=True),
                        mock.patch.object(
                            win, "confirm_unsaved_workspace_changes", return_value=True
                        ) as mock_ws,
                    ):
                        self.assertTrue(win.confirm_close_for_update())
                        mock_ws.assert_called_once()
                        self.assertFalse(
                            mock_ws.call_args.kwargs.get("discard_reverts_workspace", True)
                        )
                        self.assertFalse(win._update_quit_approved)
                        self.assertTrue(win._pending_discard_workspace)
                    win._apply_pending_workspace_discard()
                    self.assertFalse(win._pending_discard_workspace)

                    # 6. Real install_safety_state() gates recording I/O, TRC, protocol sessions.
                    self.assertEqual(updater.check_install_safety(win.install_safety_state()), ())
                    win.controller._pending_resources.add(Origin("mlg", 99, 1))
                    self.assertTrue(win.install_safety_state().recording)
                    win.controller._pending_resources.discard(Origin("mlg", 99, 1))

                    # Full BusRecording (record_trc) lifecycle: writer stays non-None after stop().
                    trc_path = Path(tmp) / "test-session.trc"
                    win.controller.bus_recording.start(trc_path, 1_700_000_000.0, 0.0)
                    self.assertTrue(win.install_safety_state().recording)
                    win.controller.bus_recording.stop()
                    assert win.controller.bus_recording.writer is not None
                    self.assertTrue(win.controller.bus_recording.writer.done.wait(timeout=3.0))
                    self.assertIsNotNone(win.controller.bus_recording.writer)
                    self.assertFalse(win.install_safety_state().recording)

                    win.controller.replay_loading = ReplayProgress(
                        filename="test.mlg",
                        stage="reading",
                        fraction=0.5,
                        detail="Loading...",
                        started_at=0.0,
                    )
                    self.assertFalse(win.install_safety_state().live_connected)
                    win.controller.replay_loading = None

                    win.controller._protocol_sessions["uds"] = cast("Any", object())
                    self.assertTrue(win.install_safety_state().live_connected)
                    win.controller._protocol_sessions.pop("uds", None)

                # 7. SettingsDialog exposes update preferences and Clear Skipped action.
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    auto_check_updates=False,
                    update_channel="prerelease",
                    skipped_version="15.1.0-rc.1",
                    parent=win,
                )
                try:
                    self.assertFalse(sdlg.auto_update_check.isChecked())
                    self.assertNotIn("30 min", sdlg.auto_update_check.text().lower())
                    self.assertEqual(sdlg.update_channel_combo.currentData(), "prerelease")
                    self.assertFalse(sdlg._skipped_row.isHidden())
                    sdlg._clear_skipped_version()
                    self.assertTrue(sdlg._skipped_row.isHidden())
                    sdlg.auto_update_check.setChecked(True)
                    sdlg._on_apply()
                    assert sdlg.result_value is not None
                    self.assertTrue(sdlg.result_value.auto_check_updates)
                    self.assertEqual(sdlg.result_value.update_channel, "prerelease")
                    self.assertEqual(sdlg.result_value.skipped_version, "")
                finally:
                    sdlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_auto_connect_disabled_by_default_and_configurable_in_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default_settings = root / "default_settings.json"
            enabled_settings = root / "enabled_settings.json"
            settings.save(enabled_settings, settings.Settings(auto_connect=True))

            # 1) Default launch (without --no-auto-connect) does not auto-connect.
            plan_default = cli.parse_cli(["--no-log-file", "--settings", str(default_settings)])
            assert isinstance(plan_default, cli.LaunchDashboard)
            with mock.patch.object(DashboardMainWindow, "_start_live_transport") as mock_start:
                win = DashboardMainWindow(plan_default)
                try:
                    self.assertFalse(win.controller.settings.auto_connect)
                    mock_start.assert_not_called()

                    # SettingsDialog exposes the auto-connect checkbox and round-trips it.
                    sdlg = SettingsDialog(
                        theme="dark",
                        channel="PCAN_USBBUS1",
                        ack=True,
                        demo=False,
                        record_trc=False,
                        auto_connect=win.controller.settings.auto_connect,
                        parent=win,
                    )
                    try:
                        self.assertFalse(sdlg.auto_connect_check.isChecked())
                        sdlg.auto_connect_check.setChecked(True)
                        sdlg._on_apply()
                        assert sdlg.result_value is not None
                        self.assertTrue(sdlg.result_value.auto_connect)
                        win.controller.store_settings(auto_connect=sdlg.result_value.auto_connect)
                        win.controller.wait_background(2.0)
                    finally:
                        sdlg.deleteLater()
                    self.assertTrue(settings.load(default_settings).auto_connect)
                finally:
                    win.shutdown()
                    win.deleteLater()
                    self.app.processEvents()

            # 2) Persisted auto_connect=True triggers _start_live_transport on startup.
            plan_enabled = cli.parse_cli(["--no-log-file", "--settings", str(enabled_settings)])
            assert isinstance(plan_enabled, cli.LaunchDashboard)
            with mock.patch.object(DashboardMainWindow, "_start_live_transport") as mock_start:
                win2 = DashboardMainWindow(plan_enabled)
                try:
                    self.assertTrue(win2.controller.settings.auto_connect)
                    mock_start.assert_called_once()
                finally:
                    win2.shutdown()
                    win2.deleteLater()
                    self.app.processEvents()

            # 3) --no-auto-connect overrides persisted auto_connect=True.
            plan_override = cli.parse_cli(
                [
                    "--no-auto-connect",
                    "--no-log-file",
                    "--settings",
                    str(enabled_settings),
                ]
            )
            assert isinstance(plan_override, cli.LaunchDashboard)
            with mock.patch.object(DashboardMainWindow, "_start_live_transport") as mock_start:
                win3 = DashboardMainWindow(plan_override)
                try:
                    self.assertTrue(win3.controller.settings.auto_connect)
                    mock_start.assert_not_called()
                    # TRC indicator lives inside status-bar clock group, not top-left of MainWindow.
                    self.assertIs(win3.trc_badge.parentWidget(), win3._clock_group)
                    self.assertTrue(win3.footer.isAncestorOf(win3.trc_badge))
                finally:
                    win3.shutdown()
                    win3.deleteLater()
                    self.app.processEvents()

    def test_persisted_connection_address_restored_on_restart_with_cli_override(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            settings.save(
                settings_path,
                settings.Settings(
                    connection=settings.ConnectionSettings(
                        provider_id="gs_usb",
                        interface="can",
                        channel="128:3",
                        channel_label="canable (128:3)",
                        bitrate=500000,
                    )
                ),
            )

            plan_default = cli.parse_cli(
                ["--no-auto-connect", "--no-log-file", "--settings", str(settings_path)]
            )
            assert isinstance(plan_default, cli.LaunchDashboard)
            self.assertFalse(plan_default.channel_explicit)
            win = DashboardMainWindow(plan_default)
            try:
                self.assertEqual(win._transport_provider, "gs_usb")
                self.assertEqual(win._transport_interface, "can")
                self.assertEqual(win._channel, "128:3")
                self.assertEqual(win._cached_channel_display_label(), "canable (128:3)")
                self.assertEqual(win._bitrate, 500000)

                # Regression: channel labels are keyed by provider_id, never shared interface="can",
                # so switching between gs_usb and sm2 never leaks another provider's label.
                self.assertNotIn(("can", "128:3"), win._channel_display_labels)
                win._transport_provider = "sm2"
                self.assertEqual(win._cached_channel_display_label(), "")
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

            plan_cli = cli.parse_cli(
                [
                    "--no-auto-connect",
                    "--no-log-file",
                    "--settings",
                    str(settings_path),
                    "--channel",
                    "can0",
                    "--bitrate",
                    "250000",
                ]
            )
            assert isinstance(plan_cli, cli.LaunchDashboard)
            self.assertTrue(plan_cli.channel_explicit)
            self.assertTrue(plan_cli.bitrate_explicit)
            win2 = DashboardMainWindow(plan_cli)
            try:
                self.assertEqual(win2._channel, "can0")
                self.assertEqual(win2._bitrate, 250000)
            finally:
                win2.shutdown()
                win2.deleteLater()
                self.app.processEvents()

            # Explicit --transport for a different provider must NOT inherit saved channel.
            plan_other = cli.parse_cli(
                [
                    "--no-auto-connect",
                    "--no-log-file",
                    "--settings",
                    str(settings_path),
                    "--transport",
                    "j2534",
                ]
            )
            assert isinstance(plan_other, cli.LaunchDashboard)
            self.assertTrue(plan_other.transport_explicit)
            win3 = DashboardMainWindow(plan_other)
            try:
                self.assertEqual(win3._transport_provider, "j2534")
                self.assertEqual(win3._transport_interface, "can")
                self.assertEqual(win3._channel, "")
            finally:
                win3.shutdown()
                win3.deleteLater()
                self.app.processEvents()

            # Saved j2534 provider with empty channel must NOT inherit PCAN_USBBUS1 default.
            settings.save(
                settings_path,
                settings.Settings(
                    connection=settings.ConnectionSettings(
                        provider_id="j2534",
                        interface="can",
                        channel="",
                        bitrate=500000,
                    )
                ),
            )
            plan_j2534_saved = cli.parse_cli(
                ["--no-auto-connect", "--no-log-file", "--settings", str(settings_path)]
            )
            assert isinstance(plan_j2534_saved, cli.LaunchDashboard)
            win4 = DashboardMainWindow(plan_j2534_saved)
            try:
                self.assertEqual(win4._transport_provider, "j2534")
                self.assertEqual(win4._transport_interface, "can")
                self.assertEqual(win4._channel, "")
            finally:
                win4.shutdown()
                win4.deleteLater()
                self.app.processEvents()

    def test_settings_dialog_log_level_and_open_logs_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            app_logs_dir = root / "app-logs"
            rec_logs_dir = root / "recordings"
            settings.save(
                settings_path,
                settings.Settings(logs_dir=str(rec_logs_dir), log_level="warning"),
            )
            plan = make_plan(settings_path)
            win = DashboardMainWindow(plan)
            try:
                self.assertEqual(win.controller.settings.log_level, "warning")
                # Constructing the window under --no-log-file does not mutate global logger state.
                self.assertEqual(logfile.current_level(), logging.INFO)

                dlg = SettingsDialog(
                    theme="dark",
                    logs_dir=str(rec_logs_dir),
                    log_level=win.controller.settings.log_level,
                    app_logs_dir=app_logs_dir,
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    initial_section="advanced",
                    parent=win,
                )
                self.assertEqual(dlg.nav_list.currentRow(), dlg._adv_tab_index)
                self.assertEqual(dlg.log_level_combo.currentData(), "warning")
                self.assertTrue(dlg.app_logs_dir_edit.isReadOnly())
                self.assertEqual(dlg.app_logs_dir_edit.text(), str(app_logs_dir))

                opened: list[str] = []

                def _fake_open(url: QUrl) -> bool:
                    opened.append(url.toLocalFile())
                    return True

                with mock.patch.object(QDesktopServices, "openUrl", _fake_open):
                    dlg.open_app_logs_btn.click()
                    dlg.open_recordings_dir_btn.click()
                self.assertTrue(app_logs_dir.is_dir())
                self.assertTrue(rec_logs_dir.is_dir())
                self.assertEqual(
                    [Path(p).resolve() for p in opened],
                    [app_logs_dir.resolve(), rec_logs_dir.resolve()],
                )
                self.assertTrue(dlg.error_label.isHidden())

                # Invalid or file-backed recordings paths report an inline error and never openUrl.
                blocking_file = root / "not-a-directory.txt"
                blocking_file.write_text("x", encoding="utf-8")
                with mock.patch.object(
                    QDesktopServices,
                    "openUrl",
                    side_effect=AssertionError("openUrl must not run for invalid folder paths"),
                ):
                    for bad_target in ("bad\x00path", str(blocking_file)):
                        dlg.logs_dir_edit.setText(bad_target)
                        dlg.open_recordings_dir_btn.click()
                        self.assertEqual(dlg.nav_list.currentRow(), dlg._rec_tab_index)
                        self.assertFalse(dlg.error_label.isHidden())
                dlg.logs_dir_edit.setText(str(rec_logs_dir))

                dlg.select_section(0)
                with mock.patch.object(QDesktopServices, "openUrl", return_value=False):
                    dlg.open_app_logs_btn.click()
                self.assertEqual(dlg.nav_list.currentRow(), dlg._adv_tab_index)
                self.assertFalse(dlg.error_label.isHidden())
                self.assertIn(str(app_logs_dir.resolve()), dlg.error_label.text())

                debug_idx = dlg.log_level_combo.findData("debug")
                self.assertGreaterEqual(debug_idx, 0)
                dlg.log_level_combo.setCurrentIndex(debug_idx)
                dlg._on_apply()
                self.assertIsNotNone(dlg.result_value)
                assert dlg.result_value is not None
                self.assertEqual(dlg.result_value.log_level, "debug")

                prev_conn = (
                    win._transport_provider,
                    win._effective_live_interface(),
                    win._channel,
                    win._bitrate,
                    win._ack,
                    tuple(sorted(win._transport_options.items())),
                )
                diag_log = app_logs_dir / logfile.FILE_NAME
                logfile.configure(diag_log, level="warning")
                win._apply_settings_result(
                    dlg.result_value,
                    prev_demo=win._demo,
                    prev_conn=prev_conn,
                )
                self.assertEqual(win.controller.settings.log_level, "debug")
                self.assertEqual(logfile.current_level(), logging.DEBUG)
                self.assertIn(
                    "INFO application log level set to DEBUG",
                    diag_log.read_text(encoding="utf-8"),
                )

                # Raising threshold (DEBUG -> ERROR) logs the transition before silencing INFO.
                err_res = replace(dlg.result_value, log_level="error")
                win._apply_settings_result(err_res, prev_demo=win._demo, prev_conn=prev_conn)
                self.assertEqual(logfile.current_level(), logging.ERROR)
                self.assertIn(
                    "INFO application log level set to ERROR",
                    diag_log.read_text(encoding="utf-8"),
                )

                self.assertTrue(win.controller.flush_settings())
                self.assertEqual(settings.load(settings_path).log_level, "error")
            finally:
                logfile.set_level(logging.INFO)
                for log in (logfile.logger(), logfile.flasher_logger()):
                    for handler in tuple(log.handlers):
                        log.removeHandler(handler)
                        handler.close()
                    log.addHandler(logging.NullHandler())
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_settings_reentrancy_legacy_gs_usb_passive_labels_and_macos_ax_guard(self) -> None:
        from nulz.qt_ui import launch as qt_launch

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            # Legacy rc.5 config using python-can/gs_usb migrates cleanly on load.
            settings_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "connection": {
                            "provider_id": "python-can",
                            "interface": "gs_usb",
                            "channel": "128:3",
                            "bitrate": 500000,
                            "listen_only": True,
                        },
                    }
                ),
                encoding="utf-8",
            )
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.assertEqual(win._transport_provider, "gs_usb")
                self.assertEqual(win._transport_interface, "can")
                self.assertEqual(win._channel, "128:3")
                self.assertTrue(win.hardware_listen_only_supported)
                self.assertEqual(
                    win.menu_actions["conn.ack"].text(),
                    "Passive CAN Mode (Listen-Only)",
                )

                # Non-hardware listen-only provider updates menu label and header badge accurately.
                win._transport_provider = "j2534"
                win._transport_interface = "can"
                win._ack = False
                win._sync_menu_states(force=True)
                self.assertFalse(win.hardware_listen_only_supported)
                self.assertIn("Adapter ACKs", win.menu_actions["conn.ack"].text())
                win._sync_source_badge(connected=True, in_replay=False, loading_replay=None)
                self.assertIn("TX DISABLED", win.source_badge.text())
                self.assertIn("ACK", win.source_badge.toolTip())

                from nulz.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog

                proto_soft = ProtocolInfoDialog(
                    win.controller,
                    channel="j2534",
                    ack=False,
                    hardware_listen_only=False,
                    parent=win,
                )
                try:
                    vals = [
                        item.text()
                        for r in range(proto_soft.table.rowCount())
                        if (item := proto_soft.table.item(r, 1)) is not None
                    ]
                    self.assertTrue(any("TX disabled (adapter ACKs)" in v for v in vals), vals)
                finally:
                    proto_soft.deleteLater()

                # Direct SettingsDialog init with legacy python-can/gs_usb also migrates.
                dlg_legacy = SettingsDialog(
                    theme="dark",
                    logs_dir="",
                    channel="128:3",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    provider_id="python-can",
                    interface="gs_usb",
                    transport_registry=win.controller.transport_registry,
                    parent=win,
                )
                try:
                    self.assertEqual(dlg_legacy._selected_provider_id(), "gs_usb")
                    self.assertEqual(dlg_legacy._selected_interface_id(), "can")
                    self.assertEqual(dlg_legacy.channel_combo.currentText(), "128:3")
                    self.assertIn("no ACK / no TX", dlg_legacy.passive_can_check.text())

                    # Switching to j2534 updates Passive CAN checkbox text to honest software TX.
                    j_idx = dlg_legacy.provider_combo.findData("j2534")
                    self.assertGreaterEqual(j_idx, 0)
                    dlg_legacy.provider_combo.setCurrentIndex(j_idx)
                    self.assertIn("adapter still sends ACK", dlg_legacy.passive_can_check.text())

                    # Manual entry of python-can/gs_usb is rejected with migration guidance.
                    pc_idx = dlg_legacy.provider_combo.findData("python-can")
                    self.assertGreaterEqual(pc_idx, 0)
                    dlg_legacy.provider_combo.setCurrentIndex(pc_idx)
                    dlg_legacy.interface_combo.setCurrentText("gs_usb")
                    self.assertIsNone(dlg_legacy._validate_connection_inputs())
                    self.assertFalse(dlg_legacy.error_label.isHidden())
                    self.assertIn("native provider 'gs_usb'", dlg_legacy.error_label.text())
                finally:
                    dlg_legacy.deleteLater()

                # Single-instance re-entrancy guard in open_settings_dialog().
                calls: list[str] = []

                class _FakeActiveSettings:
                    def select_section_by_key(self, key: str) -> bool:
                        calls.append(f"section:{key}")
                        return True

                    def raise_(self) -> None:
                        calls.append("raise")

                    def activateWindow(self) -> None:
                        calls.append("activate")

                win._active_settings_dialog = cast("Any", _FakeActiveSettings())
                self.assertFalse(win.open_settings_dialog(section="connection"))
                self.assertEqual(calls, ["section:connection", "raise", "activate"])

                class _DeletedSettings:
                    def raise_(self) -> None:
                        raise RuntimeError("Internal C++ object already deleted")

                win._active_settings_dialog = cast("Any", _DeletedSettings())
                win._flashing_active = True  # block exec() right after stale-ref cleanup
                self.assertFalse(win.open_settings_dialog())
                self.assertIsNone(win._active_settings_dialog)
                win._flashing_active = False
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

        # Verify macOS Qt accessibility crash guard version & platform gating.
        self.assertEqual(qt_launch._parse_qt_version("6.11.2"), (6, 11, 2))
        self.assertEqual(qt_launch._parse_qt_version("6.12.1-beta1"), (6, 12, 1))
        self.assertIsNone(qt_launch._parse_qt_version("invalid"))
        self.assertFalse(qt_launch._install_macos_qt_accessibility_guard("offscreen"))
        self.assertFalse(
            qt_launch._install_macos_qt_accessibility_guard("cocoa", qt_version="6.12.1")
        )
        with mock.patch.object(qt_launch.sys, "platform", "linux"):
            self.assertFalse(
                qt_launch._install_macos_qt_accessibility_guard("cocoa", qt_version="6.11.2")
            )


if __name__ == "__main__":
    unittest.main()
